"""Signal, through signal-cli's HTTP daemon.

Signal has no bot API. signal-cli acts as a linked device of a phone that
holds a Signal account, and Switch talks to it over HTTP (`daemon.py`): one
event stream per account, JSON-RPC calls to send. The daemon holds the keys.

Two modes (`SignalConnectionConfig.event_delivery`):

- `shared`: the official app, on the server's own daemon, handed over by the
  installer (`attach_shared_connection`).
- `own_connection`: a daemon the workspace runs, reached through the guarded
  client.

Who reaches Switch, as on WhatsApp:

- A direct chat is the buddy chat of whoever linked that Signal account; a
  stranger gets the lobby hello at most once a day, and never anyone in the
  phone's own synced contacts.
- A group becomes a room only when a linked member adds the account to it.
  Any other group it finds itself in, it leaves.

Nothing is relayed until the phone confirms the connection, by sending the
code Switch shows to Note to Self (`adapter_state["confirmation"]`): someone
who links a personal Signal by mistake would otherwise hand Switch every
message they get. Messages typed on the phone are ignored after that.

People are known by their ACI. A person's phone number is never shown to a
room or an agent: they are named by their profile name, or a short tag.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import hmac
import logging
import mimetypes
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, Literal
from urllib.parse import quote

import httpx

from switch_core.bridges.collaboration.adapter import (
    UNSENT_HTTPX_ERRORS,
    ActivityMark,
    ActivityMarkRefused,
    AgentIdentity,
    AttentionAction,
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
from switch_core.bridges.collaboration.inbound_files import over_limit, too_large
from switch_core.bridges.collaboration.models import (
    Attachment,
    AttachmentFailure,
    BridgeCredentialError,
    BridgeErrorKind,
    BridgeOperationError,
    ChannelCreationUnsupported,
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
    InboundMessage,
    InboundUserJoin,
    InboundUserLeave,
    KnownUserLabel,
    OutboundAttachment,
    PendingFile,
    PrivateNoticeDelivery,
)
from switch_core.bridges.collaboration.session.renderers import (
    PICKS_ACTION,
    Control,
    numbered_label,
    offered_controls,
    position_action,
)
from switch_core.bridges.collaboration.session.renderers.neutral import (
    render_request,
)
from switch_core.bridges.collaboration.signal.config import (
    ACI,
    E164,
    SignalConnectionConfig,
    check_own_daemon,
    claimed_daemon,
    edit_needs_secret,
    editable_keys,
    find_account,
)
from switch_core.bridges.collaboration.signal.daemon import (
    INVALID_PARAMS,
    STREAM_READ_TIMEOUT,
    SignalAccount,
    SignalAccountSession,
    SignalAnswerLost,
    SignalAnswerTooLarge,
    SignalAnswerUnreadable,
    SignalDaemon,
    SignalDaemonError,
    SignalDaemonUnauthorized,
    SignalEvent,
    SignalHostRefused,
    SignalStreamSilent,
    normalize_aci,
)
from switch_core.bridges.collaboration.signal.formatting import (
    fit_utf16,
    mark_mentions,
    place_mentions,
    split_message,
    to_signal_text,
    utf16_len,
    write_mentions,
)
from switch_core.bridges.collaboration.signal.sends import (
    TRANSIENT_RETRY_AFTER,
    RecipientResult,
    SignalRefused,
    SignalThrottled,
    read_send_result,
    redact_numbers,
    refusal_of,
)
from switch_core.outbound import (
    OutboundHostUnresolved,
    OutboundPolicy,
    OutboundURLRefused,
)
from switch_core.sessions.contract import ApprovalContent

__all__ = ["SignalAdapter", "SignalConnectionConfig"]

logger = logging.getLogger(__name__)

#: A group's channel id is this prefix and the group's id; any other channel
#: is a direct chat, named by the other person's ACI.
GROUP_PREFIX = "group."

#: Past this a body goes as several messages. signal-cli already sends a body
#: over Signal's own 2000 characters as a long-text attachment, which Signal's
#: apps show whole, so only a very long one is split.
MAX_MESSAGE = 30_000

#: Signal's limit on one attachment.
MAX_ATTACHMENT_BYTES = 100 * 1024 * 1024

#: Signal's limits on a poll, in UTF-16 code units, checked by signal-cli.
POLL_QUESTION_LIMIT = 200
POLL_OPTION_LIMIT = 100
POLL_OPTIONS = range(2, 11)

_WORKING_REACTION = "\U0001f440"

#: Messages sent longer ago than this when they arrive are not relayed: a
#: backlog after a long stop, which no agent should start answering now.
_STALE_AFTER = timedelta(days=7)

#: How long a confirmation code waits for the phone before a shared
#: connection says so; the official app's sweep deletes the account after it.
CONFIRMATION_DEADLINE = timedelta(hours=24)

#: How long an answer to whether the official app's health check wants the
#: account linked again is trusted before asking again.
RELINK_CHECK_SECONDS = 30.0

#: How long a shared connection trusts the last answer to who holds its
#: account (`_account_holder`) before a send asks again.
HOLDER_CHECK_SECONDS = 60.0

_COMMAND = re.compile(r"^!([A-Za-z][\w-]*)(?:\s+(.*))?$", re.DOTALL)
#: signal-cli's attachment ids: random letters and digits, and an extension.
_ATTACHMENT_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}(\.[A-Za-z0-9]{1,16})?$")
_MIMETYPE = re.compile(r"^[A-Za-z0-9][\w.+-]{0,63}/[A-Za-z0-9][\w.+-]{0,127}$")
_UNSAFE_FILENAME = re.compile(r"[\x00-\x1f\x7f/\\;,:\"<>|?*]")
_PHONE_LIKE = re.compile(r"^[\s+()\d.-]*\d[\s+()\d.-]*$")
#: A run of digits and whatever else but letters falls between them, as a
#: phone number is written with spaces, dots, dashes of any length, slashes
#: or underscores; one of `_PHONE_DIGITS` digits or more is taken out of a
#: name as a number.
_DIGIT_RUN = re.compile(r"\+?\(?\d[\d\W_]*\d\)?")
_PHONE_DIGITS = 7

#: The names in a signal-cli contact that come from the phone: its address
#: book (synced as `givenName`, `familyName`, `nickName`, with `name` the
#: first two joined) or a nickname its owner gave the person in Signal
#: (`nickGivenName`, `nickFamilyName`).
_PHONE_NAME_FIELDS = (
    "name",
    "givenName",
    "familyName",
    "nickName",
    "nickGivenName",
    "nickFamilyName",
)

#: The long-text attachment a Signal app sends a long body as; signal-cli
#: puts its text in the message already.
_LONG_TEXT = "text/x-signal-plain"

_ASTERISK_OPERATOR = "∗"

#: How long someone told that Switch can't relay what they sent (a call, a
#: view-once message) goes untold of it again.
_TELL_EVERY_SECONDS = 86_400.0

#: Kept bounded: anyone may write to the number.
_PEOPLE_KEPT = 10_000
_REFS_KEPT = 512
_TOLD_KEPT = 1_000
#: What `disappearing_told` keeps for each chat (`_told_mark`). Anything else
#: there, such as a chat id an earlier build kept, is dropped when read.
_TOLD_MARK = re.compile(r"^[0-9a-f]{32}$")

_ReceiptKind = Literal["read", "viewed"]

#: Who holds a shared connection's account now, as that connection sees it
#: (`set_install_check`): its own install, which may not point at the bridge
#: yet while the install flow sets it up; no install at all; no install, with
#: the account still on the daemon because the daemon could not delete it as
#: its install ended (`deleting`); or another connection's install, in this
#: workspace or another.
AccountHolder = Literal["this_connection", "nobody", "deleting", "another_connection"]

#: What a `getAttachment` answer carries besides the file's base64.
_ATTACHMENT_ANSWER_OVERHEAD = 4096

#: The calls that send something to someone from the account.
_SENDS = frozenset(
    {
        "send",
        "sendReaction",
        "sendReceipt",
        "sendTyping",
        "remoteDelete",
        "sendPollCreate",
        "sendPollTerminate",
    }
)


class SignalAccountUnavailable(BridgeOperationError):
    """The connection hasn't found its account on the daemon (yet, or any
    more), so nothing was sent."""


@dataclass
class _Group:
    name: str
    members: set[str]
    member: bool
    pending: bool


@dataclass(frozen=True)
class _Contact:
    """One of the account's contacts as signal-cli lists them. signal-cli
    counts as a contact everyone the account has written to directly, and
    anyone whose chat with it has disappearing messages on, as well as the
    people the phone knows; only `on_phone` says the phone knows them."""

    #: The phone has a name for them (`_PHONE_NAME_FIELDS`).
    on_phone: bool
    #: The name they gave themselves in Signal, when signal-cli has it.
    profile_name: str | None


@dataclass
class _Poll:
    token: str
    channel_id: str


@dataclass
class _Typing:
    refs: set[str] = field(default_factory=set)
    task: asyncio.Task[None] | None = None


class SignalAdapter(PlatformAdapter):
    display_name: ClassVar[str] = "Signal"
    docs_slug: ClassVar[str | None] = None
    supports_channel_creation: ClassVar[bool] = False
    supports_private_channels: ClassVar[bool] = False
    #: One reader per account: the stream is opened only where the bridge is
    #: held. Every process can send.
    keeps_quiet_unless_listening: ClassVar[bool] = True
    private_notice_delivery: ClassVar[PrivateNoticeDelivery] = "direct_message"
    supports_directory_search: ClassVar[bool] = False
    renders_custom_url_schemes: ClassVar[bool] = False
    draws_session_activity: ClassVar[bool] = True
    #: Signal's apps cap edits of one message at ten, which a turn outruns.
    edits_messages: bool = False
    direct_chats_are_buddy_chats: ClassVar[bool] = True
    separate_attention_slot: ClassVar[bool] = True
    notifies_only_by_mention: ClassVar[bool] = False
    every_message_notifies_members: ClassVar[bool] = True
    supports_activity_reactions: ClassVar[bool] = True
    activity_reactions_per_agent: ClassVar[bool] = False
    rooms_only_for_linked_members: ClassVar[bool] = True
    lobby_notice_every_seconds: ClassVar[float] = 86_400.0
    lobby_notices_per_day: ClassVar[int | None] = 20
    persists_adapter_state: ClassVar[bool] = True
    keeps_people_on_platform: ClassVar[bool] = True

    #: Whether a single-choice card in a direct chat is a poll, as it is in a
    #: group, or numbered text only.
    POLLS_IN_DIRECT_CHATS: ClassVar[bool] = True

    #: How often the typing indicator is sent again while a turn is open, and
    #: when it is given up on.
    typing_every_seconds: ClassVar[float] = 10.0
    typing_gives_up_seconds: ClassVar[float] = 900.0
    #: How often the stream position is saved, at most.
    position_save_seconds: ClassVar[float] = 5.0
    #: How long a run of too-old messages is counted before the chat is told.
    stale_notice_after_seconds: ClassVar[float] = 5.0
    #: How long unbridged groups are left alone after the stream opens, so a
    #: replayed add is heard before the sweep.
    group_sweep_after_seconds: ClassVar[float] = 30.0
    #: How long the account's synced contacts are trusted before asked again.
    contacts_fresh_seconds: ClassVar[float] = 600.0
    #: How long a profile asked for one person outside the contacts is kept:
    #: each ask has signal-cli fetch it from Signal, which limits that.
    profile_fresh_seconds: ClassVar[float] = 21_600.0
    #: How long the contacts and profiles are not asked for again after the
    #: daemon failed to give them, so a failing daemon doesn't hold up every
    #: message behind another ask; and how long a profile asked for one
    #: person that came back with no name is kept.
    contacts_retry_seconds: ClassVar[float] = 45.0
    #: The wait before the stream is opened again, doubling to the most.
    first_backoff_seconds: ClassVar[float] = 1.0
    max_backoff_seconds: ClassVar[float] = 30.0
    #: How often an open stream checks, between events, that the bridge is
    #: still surely held: an idle stream carries only keepalives, which
    #: never reach the adapter.
    hold_check_seconds: ClassVar[float] = 1.0
    #: How long a stream has to stay open, with no error, to count as open
    #: before its first event: longer than its read timeout
    #: (`STREAM_READ_TIMEOUT`), so one whose daemon never answers has failed
    #: by then.
    stream_settles_seconds: ClassVar[float] = 60.0
    #: How many failures to open or read the stream, one after another,
    #: before an own connection says the daemon can't be reached.
    stream_failures_before_attention: ClassVar[int] = 6
    #: How often an own daemon is asked, while the stream is open, whether
    #: it still has the account: signal-cli keeps the stream going on
    #: keepalives after the phone unlinks the device.
    account_check_seconds: ClassVar[float] = 300.0

    def __init__(self, *, config: SignalConnectionConfig) -> None:
        super().__init__()
        self._config = config
        self._daemon: SignalDaemon | None = None
        self._session: SignalAccountSession | None = None
        self._aci: str | None = None
        self._number: str | None = config.number
        self._confirmed = False
        self._confirmation_loaded = False
        self._listener: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        # What a workspace admin has to do, by kind (`attention`).
        self._attentions: dict[str, str] = {}
        # What keeps the listening copy's stream from working, a key of
        # `_STREAM_NOTES`, and how many tries to open it have failed running.
        self._stream_trouble: str | None = None
        self._stream_failures = 0
        self._stream_opened = False
        # When an own connection last looked for its account on the daemon
        # outside the stream (`_find_lost_account`, `_look_for_account_soon`).
        self._looked_at: float | None = None
        self._tenant_id: str | None = None
        self._bridge_id: str | None = None
        # Whether the official app's health check wants this account linked
        # again (`set_relink_check`), and when that was last asked.
        self._relink_check: Callable[[str, str], Awaitable[bool]] | None = None
        # Who holds a shared connection's account now (`set_install_check`).
        self._install_check: (
            Callable[[str, str, str], Awaitable[AccountHolder]] | None
        ) = None
        # The last answer to that, and when it was given.
        self._holder: AccountHolder | None = None
        self._holder_at: float | None = None
        self._relink_needed = False
        self._relink_asked_at: float | None = None
        # Each person's handle by ACI, and back, for mentions both ways.
        self._handles: OrderedDict[str, str] = OrderedDict()
        self._people: OrderedDict[str, str] = OrderedDict()
        self._contacts: dict[str, _Contact] | None = None
        self._contacts_at = 0.0
        # When the daemon last failed to give contacts or a profile.
        self._contacts_failed_at: float | None = None
        # People outside the contacts, as signal-cli gave them alone, and when.
        self._recipients: OrderedDict[str, tuple[_Contact | None, float]] = (
            OrderedDict()
        )
        self._groups: dict[str, _Group] = {}
        # Groups a linked member brought the account into on this run, whose
        # rooms the core may not have made yet.
        self._admitted: set[str] = set()
        # Groups whose last update could not be handled on this run, by who
        # sent it: whether to stay is decided again, never taken as decided
        # against (`_group_changed`).
        self._unsettled: dict[str, str] = {}
        self._left: set[str] = set()
        self._polls: OrderedDict[str, _Poll] = OrderedDict()
        self._further_refs: OrderedDict[str, list[str]] = OrderedDict()
        self._typing: dict[str, _Typing] = {}
        self._partial_told: dict[tuple[str, frozenset[str]], float] = {}
        # When each linked member was last told each thing (`_tell_member`).
        self._told_at: dict[tuple[str, str], float] = {}
        self._stale: dict[str, int] = {}
        self._last_event_id: str | None = self._stored_position()
        self._saved_event_id = self._last_event_id
        self._saved_at = 0.0
        self._position_task: asyncio.Task[None] | None = None
        self._swept = False

    # ── Declarations ─────────────────────────────────────────────────────────

    @classmethod
    def claimed_workspace(cls, connection_config: dict[str, object]) -> str | None:
        """An own connection claims its daemon's address, never the account:
        a daemon the workspace runs proves nothing about accounts, and a
        claim on one would let a fake daemon squat it. A shared connection
        claims nothing here; its install row is the claim."""
        return claimed_daemon(SignalConnectionConfig.model_validate(connection_config))

    @classmethod
    def outbound_urls(cls, connection_config: dict[str, object]) -> list[str]:
        config = SignalConnectionConfig.model_validate(connection_config)
        return [config.daemon_url] if config.daemon_url and not config.shared else []

    @classmethod
    def editable_config_keys(
        cls, connection_config: Mapping[str, object]
    ) -> frozenset[str] | None:
        """None of a shared connection's: they point the server's daemon at an
        account. All of an own one's, which are re-checked on edit."""
        return editable_keys(connection_config)

    @classmethod
    def edit_needs_credentials(
        cls, current: Mapping[str, object], changes: Mapping[str, object]
    ) -> str | None:
        """An own connection moved to another daemon address needs the
        daemon's secret again (`edit_needs_secret`)."""
        return edit_needs_secret(current, changes)

    @classmethod
    async def verify_credentials(
        cls,
        connection_config: dict[str, object],
        *,
        outbound_policy: OutboundPolicy,
    ) -> None:
        """For an own connection: the daemon is reachable and allowed, runs a
        recent enough multi-account signal-cli, and has the account, which
        resolves to an ACI. A shared connection's daemon is server config,
        checked by the installer."""
        config = SignalConnectionConfig.model_validate(connection_config)
        if config.shared:
            return
        assert config.daemon_url is not None
        check = await check_own_daemon(
            config.daemon_url, config.daemon_secret, outbound_policy
        )
        found = find_account(check.accounts, config.account)
        if found is None:
            raise BridgeCredentialError(
                f"That daemon has no Signal account {config.account} "
                f"({len(check.accounts)} account(s) on it). Link the phone to "
                "the daemon first, or enter an account it has."
            )
        if not ACI.fullmatch(found.aci):
            raise BridgeCredentialError(
                f"The daemon gave no valid ACI for {config.account}, so Switch "
                "can't tell its messages apart. Link the account again."
            )

    @classmethod
    def classify_failure(cls, exc: BaseException) -> FailureReason | None:
        if isinstance(exc, SignalDaemonUnauthorized):
            return "auth_failed"
        if isinstance(exc, SignalDaemonError):
            return "platform_error"
        if isinstance(exc, httpx.RequestError):
            return "network"
        return None

    @classmethod
    def classify_error(cls, exc: BaseException) -> BridgeErrorKind | None:
        if isinstance(exc, SignalDaemonUnauthorized):
            return "auth"
        if isinstance(exc, SignalThrottled):
            return "rate_limited"
        if isinstance(exc, SignalRefused):
            return "not_found" if exc.gone else "forbidden"
        if isinstance(exc, SignalDaemonError):
            return "platform_error"
        return None

    @classmethod
    def classify_refusal(cls, exc: BaseException) -> RefusalKind:
        """An unregistered recipient or a group the account is out of is
        "permanent", so the room isn't held retrying it; an announcement-only
        group "bounded"; a rate limit or a failure on the way "transient".
        A call signal-cli may have carried out already is "permanent" too:
        its answer was lost on the way (`SignalAnswerLost`) or could not be
        read once it came (`SignalAnswerUnreadable`), and making it again
        could post the same message twice."""
        seen: BaseException | None = exc
        while seen is not None:
            if isinstance(seen, RichContentThrottled | SignalThrottled):
                return "transient"
            if isinstance(seen, SignalRefused):
                return seen.kind
            if isinstance(seen, SignalAnswerLost | SignalAnswerUnreadable):
                return "permanent"
            seen = seen.__cause__
        return "transient"

    @classmethod
    def refused_as_gone(cls, exc: BaseException) -> bool:
        return _refusal_in(exc, lambda refused: refused.gone)

    @classmethod
    def gone_for_certain(cls, exc: BaseException) -> bool:
        """signal-cli says so only for a group the account has left, was
        removed from, or never knew."""
        return _refusal_in(exc, lambda refused: refused.gone)

    async def confirm_gone(self, channel_id: str, exc: BaseException) -> bool:
        """Ask signal-cli again whether the account is in the group."""
        group_id = _group_id(channel_id)
        if group_id is None:
            return True
        try:
            info = await self._group_info(group_id)
        except (SignalDaemonError, httpx.HTTPError) as error:
            logger.warning(
                "Could not ask signal-cli whether Signal group %s is gone (%s); "
                "taking the refusal at its word",
                channel_id,
                error,
            )
            return True
        return info is None or not info.member

    def is_placeholder_username(self, username: str) -> bool:
        return (
            username.startswith("signal_")
            or _PHONE_LIKE.fullmatch(username) is not None
        )

    def known_user_label(
        self, external_user_id: str, external_username: str
    ) -> KnownUserLabel:
        """A person by the name their handle was made from, never by their
        number: the account search is seen by the whole workspace."""
        stem = re.sub(r"_[0-9a-f]{8}$", "", external_username)
        if not stem or self.is_placeholder_username(external_username):
            return KnownUserLabel(
                display_name="Signal user (no profile name)", has_handle=False
            )
        return KnownUserLabel(display_name=stem, has_handle=False)

    @classmethod
    def link_code_instructions(
        cls, code: str, connection_config: Mapping[str, object]
    ) -> str:
        command = cls.typed_command("link-account", code, connection_config)
        return (
            f"Send `{command}` from that Signal account to "
            f"{_number_named(connection_config)}, in a direct chat with it."
        )

    @classmethod
    def unlink_account_instructions(
        cls, name: str, connection_config: Mapping[str, object]
    ) -> str:
        command = cls.typed_command("unlink-account", name, connection_config)
        return (
            f"send `{command}` from this account in your Signal chat with "
            f"{_number_named(connection_config)}"
        )

    def lobby_notice(self, command: str) -> str:
        settings = (
            f"[link it in Switch]({self.gateway_public_url.rstrip('/')}"
            "/settings/messaging-apps)"
            if self.gateway_public_url
            else "link it in Switch, under Settings → Messaging apps"
        )
        return (
            "👋 Hi, I'm Switch. Write here and your switch-buddy answers. If "
            f"this Signal account isn't linked to your Switch account yet, "
            f"{settings} first."
        )

    def render_app_mention(self, token: str) -> str:
        return "@Switch"

    async def may_greet(self, external_user_id: str) -> bool:
        """Never anyone the phone knows (`_Contact.on_phone`): they know its
        owner, and a hello from a bot on their friend's number is the last
        thing they expect. Someone signal-cli lists only because the account
        wrote to them, or because their chat has disappearing messages on, is
        greeted as anyone else is. When the contacts can't be read, nobody
        is greeted."""
        contacts = await self._synced_contacts()
        if contacts is None:
            return False
        contact = contacts.get(external_user_id)
        return contact is None or not contact.on_phone

    async def attention(self) -> str | None:
        self._look_for_account_soon()
        notes = dict(self._attentions)
        if not self._listening and self.adapter_state.get("install_missing") is True:
            notes["not_installed"] = _NOT_INSTALLED
        stream = self._stream_note()
        if stream is not None:
            notes["stream"] = stream
        found = [
            notes[kind]
            for kind in (
                "pre_v5",
                "no_daemon",
                "not_installed",
                "stream",
                "link_again",
                "captcha",
            )
            if kind in notes
        ]
        awaited = self._awaited_confirmation()
        overdue = self._confirmation_overdue(awaited)
        if awaited is not None and overdue is None:
            found.append(
                f"Confirm this Signal account from its phone: send "
                f"{awaited['code']} to Note to Self in Signal."
            )
        if (
            "link_again" not in self._attentions
            and overdue is None
            and await self._server_lost_account()
        ):
            found.insert(0, _LINK_AGAIN_OFFICIAL)
        if overdue is not None:
            found.append(overdue)
        return " ".join(found) if found else None

    async def attention_action(self) -> AttentionAction | None:
        """Link again, only while the account has to be linked again: an own
        daemon that lost it, or the official app's health check finding it
        gone from the server's daemon. Never for the phone's confirmation or
        a captcha, which a new link would not resolve, nor once the
        confirmation is overdue: that connection is started over, not linked
        again."""
        if "link_again" in self._attentions:
            return "link_again_own_daemon"
        overdue = self._confirmation_overdue(self._awaited_confirmation())
        if overdue is None and await self._server_lost_account():
            return "link_again"
        return None

    def set_tenant_id(self, tenant_id: str) -> None:
        self._tenant_id = tenant_id

    def set_bridge_id(self, bridge_id: str) -> None:
        self._bridge_id = bridge_id

    def set_relink_check(self, check: Callable[[str, str], Awaitable[bool]]) -> None:
        """How a connection on the official app asks whether the server's
        health check found its account gone and wants it linked again:
        `check(tenant_id, aci)`. From the installer's bridge-starting
        listener, beside `attach_shared_connection`."""
        self._relink_check = check

    def set_install_check(
        self, check: Callable[[str, str, str], Awaitable[AccountHolder]]
    ) -> None:
        """How a connection on the official app asks who holds its account
        now: `check(tenant_id, aci, bridge_id)`. Asked before its stream is
        opened and before it deletes the account. From the installer's
        bridge-starting listener, beside `attach_shared_connection`."""
        self._install_check = check

    def _require_install_check(self) -> None:
        if (
            self._install_check is None
            or self._tenant_id is None
            or self._bridge_id is None
        ):
            raise RuntimeError(
                "set_install_check, set_tenant_id and set_bridge_id were not all "
                "called before a connection on the official Signal app started"
            )

    async def _account_holder(self) -> AccountHolder:
        self._require_install_check()
        assert self._install_check is not None
        assert self._tenant_id is not None and self._bridge_id is not None
        holder = await self._install_check(
            self._tenant_id, self._aci or self._config.account, self._bridge_id
        )
        self._holder = holder
        self._holder_at = time.monotonic()
        return holder

    async def _recent_holder(self) -> AccountHolder:
        """Who holds the account, as last asked (by `_until_installed`, a
        send, `withdraw` or `forget_person`) within `HOLDER_CHECK_SECONDS`,
        or asked now."""
        if (
            self._holder is not None
            and self._holder_at is not None
            and time.monotonic() - self._holder_at < HOLDER_CHECK_SECONDS
        ):
            return self._holder
        return await self._account_holder()

    @property
    def on_server_daemon(self) -> bool:
        """Whether this connection runs on the official app's daemon."""
        return self._config.shared

    async def _server_lost_account(self) -> bool:
        """Whether the official app's health check wants this account linked
        again. Asked at most every `RELINK_CHECK_SECONDS`; a failure to ask
        is logged and the last answer kept."""
        if (
            not self._config.shared
            or self._relink_check is None
            or self._tenant_id is None
        ):
            return False
        now = time.monotonic()
        if (
            self._relink_asked_at is not None
            and now - self._relink_asked_at < RELINK_CHECK_SECONDS
        ):
            return self._relink_needed
        try:
            self._relink_needed = await self._relink_check(
                self._tenant_id, self._aci or self._config.account
            )
        except Exception:
            logger.exception(
                "Could not read whether Signal account %s has to be linked again",
                self._logged_account(),
            )
            return self._relink_needed
        self._relink_asked_at = now
        return self._relink_needed

    # ── Lifecycle ────────────────────────────────────────────────────────────

    def attach_shared_connection(self, connection: Any) -> None:
        """The server's daemon, for a connection on the official app. Before
        `start`, from the installer's bridge-starting listener."""
        if not self._config.shared:
            raise ValueError(
                "Only a connection on the official Signal app runs on the "
                "server's daemon"
            )
        if not isinstance(connection, SignalDaemon):
            raise TypeError(f"Not a Signal daemon: {type(connection).__name__}")
        self._daemon = connection

    async def start(
        self,
        on_message: Callable[[InboundMessage], Awaitable[None]],
        on_command: Callable[[InboundCommand], Awaitable[None]],
        on_agent_joined: Callable[[InboundAgentJoin], Awaitable[None]],
        on_user_joined: Callable[[InboundUserJoin], Awaitable[None]],
        on_app_joined: Callable[[InboundAppJoin], Awaitable[None]],
    ) -> None:
        """Resolve the account, then, where the bridge is held, open its
        stream. An own daemon that is down or refusing as the connection
        starts is waited out: the stream keeps trying and says what is wrong
        (`_stream_failed`), and a quiet copy looks for the account again when
        it needs it (`_find_lost_account`).

        A connection stored by an earlier release does not run at all: it
        was set up to link someone's own phone, guarded by an allow-list
        this release no longer has, and without that list it would answer
        every personal contact. It waits, with an attention, for an admin to
        connect Signal again."""
        self._on_message = on_message
        self._on_command = on_command
        self._on_agent_joined = on_agent_joined
        self._on_user_joined = on_user_joined
        self._on_app_joined = on_app_joined
        if self._config.pre_v5:
            self._attentions["pre_v5"] = (
                "Signal connections changed: Switch now needs a Signal number "
                "kept for it, confirmed from its phone, and no longer uses an "
                "allow-list. This connection was set up before that and is "
                "paused. Disconnect it and connect Signal again. Its rooms stay "
                "in Switch, no longer linked to Signal, and their messages up "
                "to then are deleted 30 days later."
            )
            logger.error(
                "Signal connection set up by an earlier release is paused until "
                "it is connected again"
            )
            return
        if self._config.shared:
            if self._daemon is None:
                self._attentions["no_daemon"] = (
                    "This Signal connection uses this server's official Signal "
                    "app, which is not turned on here, so it is paused. Ask the "
                    "server's operator to set SIGNAL_DAEMON_URL and "
                    "SIGNAL_DAEMON_SECRET, or disconnect it (Disconnect… in its "
                    "menu under Messaging apps on the dashboard, or Disconnect "
                    "app… on Console's Messaging apps card) and connect your "
                    "own signal-cli instead. With the app off, disconnecting "
                    "can't delete Switch's copy of the account from the daemon "
                    "that held it: the operator has to."
                )
                logger.error(
                    "Signal connection on the official app is paused: this "
                    "server has no Signal daemon (SIGNAL_DAEMON_URL and "
                    "SIGNAL_DAEMON_SECRET are unset)"
                )
                return
        else:
            assert self._config.daemon_url is not None
            try:
                self._daemon = SignalDaemon.for_workspace(
                    self._config.daemon_url,
                    self._config.daemon_secret,
                    self.outbound_policy,
                )
            except ValueError as exc:
                raise BridgeCredentialError(str(exc)) from exc
        try:
            await self._resolve_account()
        except (SignalDaemonError, httpx.HTTPError, OutboundHostUnresolved) as exc:
            if self._config.shared:
                raise
            logger.warning(
                "Could not find Signal account %s on its daemon as the "
                "connection started (%r); trying again",
                self._logged_account(),
                exc,
            )
        if not self._listening:
            return
        self._listener = asyncio.create_task(self._listen())
        self._listener.add_done_callback(self._listener_ended)

    def _listener_ended(self, task: asyncio.Task[None]) -> None:
        """The stream's task ends only when the bridge stops it. Ending any
        other way leaves the connection looking healthy while nothing sent
        to the account reaches Switch, so it is said in the log and on the
        connection (`attention`), for quiet copies too."""
        if task.cancelled():
            return
        logger.error(
            "The Signal event stream for %s stopped; nothing sent to the account "
            "reaches Switch until the connection is restarted",
            self._logged_account(),
            exc_info=task.exception(),
        )
        self._stream_trouble = "stopped"
        self._spawn(self._save_stream_trouble())

    async def stop(self) -> None:
        for task in [self._listener, self._position_task, *self._tasks]:
            if task is not None:
                task.cancel()
        for typing in self._typing.values():
            if typing.task is not None:
                typing.task.cancel()
        for task in [self._listener, self._position_task, *self._tasks]:
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._listener = None
        self._typing.clear()
        await self._save_position()
        if self._daemon is not None and not self._config.shared:
            await self._daemon.aclose()

    async def withdraw(self, others: Sequence[PlatformAdapter]) -> None:
        """A shared connection's account is deleted from the server's daemon:
        its keys, sessions and messages. An own connection's daemon is the
        workspace's, and the account on it is left as it is. The installer
        has usually deleted it already (`SignalInstaller.release`), and
        deleting it again succeeds. Never once another connection's install
        holds the account: a leftover connection deleted after the account
        was linked again elsewhere would take it from that connection. That
        is read from the installs, not `others`, which knows only this
        process's bridges."""
        if not self._config.shared or self._daemon is None:
            return
        account = self._aci or self._config.account
        if await self._account_holder() == "another_connection":
            logger.warning(
                "Left Signal account %s on the server's daemon as bridge %s is "
                "removed: another connection's install holds it now",
                account,
                self._bridge_id,
            )
            return
        await self._daemon.delete_local_account_data(account)

    async def forget_person(self, external_user_id: str) -> None:
        """Forget the person on this connection's account only
        (`removeContact --forget`): their profile, keys and sessions as the
        daemon keeps them. Needs no start: an erasure asks a copy that never
        started where the bridge isn't running, and an own connection's
        daemon is then reached for this call alone. Raises when the account
        can't be reached, so the erasure says so.

        A connection from an earlier release forgets nothing: it never runs,
        its people are known by phone number, and the account it used was
        someone's own phone, which Switch keeps no one on. A shared
        connection leaves the account alone once no install holds it (the
        disconnect deleted it, and nothing is left there) or another
        connection's does (what is on it is that connection's now). One the
        daemon could not delete as its install ended is still there, with
        the person on it, and can't be reached: that raises, so the erasure
        says so."""
        if self._config.pre_v5:
            logger.warning(
                "Signal bridge %s was set up by an earlier release and is "
                "paused, so a person erased from it is not forgotten on its "
                "daemon",
                self._bridge_id,
            )
            return
        recipient = normalize_aci(external_user_id)
        if recipient is None:
            raise ValueError(
                "Signal people are known by their ACI, and this identity is not one"
            )
        self._handles.pop(recipient, None)
        for handle in [h for h, aci in self._people.items() if aci == recipient]:
            del self._people[handle]
        self._recipients.pop(recipient, None)
        if self._contacts is not None:
            self._contacts.pop(recipient, None)
        if self._daemon is not None:
            if self._config.shared:
                holder = await self._account_holder()
                if holder == "another_connection":
                    logger.warning(
                        "Did not forget a person on Signal account %s for bridge "
                        "%s: another connection's install holds the account now",
                        self._aci or self._config.account,
                        self._bridge_id,
                    )
                    return
                if holder == "nobody":
                    logger.info(
                        "No install holds Signal account %s of bridge %s, so "
                        "it is off the server's daemon and nothing about the "
                        "person is left there to forget",
                        self._aci or self._config.account,
                        self._bridge_id,
                    )
                    return
                if holder == "deleting":
                    raise BridgeOperationError(
                        "This connection's Signal account was disconnected, "
                        "but the server's Signal daemon couldn't delete it, so "
                        "what it keeps of this person stays there until the "
                        "account is deleted. The server's operator has been "
                        "told how to remove it."
                    )
            await self._find_lost_account(every=0.0)
            if self._aci is None and not self._config.shared:
                raise BridgeOperationError(
                    "This Signal connection hasn't found its account on the "
                    "daemon, so the person can't be forgotten there"
                )
            await self._daemon.forget_contact(
                self._aci or self._config.account, recipient
            )
            return
        account = self._config.account
        if self._config.shared:
            raise RuntimeError(
                "This connection uses the server's official Signal app, which "
                "is not turned on here, so its account can't be reached to "
                "forget this person"
            )
        assert self._config.daemon_url is not None
        daemon = SignalDaemon.for_workspace(
            self._config.daemon_url, self._config.daemon_secret, self.outbound_policy
        )
        try:
            await daemon.forget_contact(account, recipient)
        finally:
            await daemon.aclose()

    async def _resolve_account(self) -> bool:
        """Find the account on the daemon. False, with an attention and no
        session (which closes an open stream), when an own connection's
        daemon no longer has it; a shared connection's outage is the
        operator's, so it is logged and the configured ACI used."""
        assert self._daemon is not None
        try:
            accounts = await self._daemon.list_accounts()
        except SignalDaemonError as exc:
            if not self._config.shared:
                raise
            logger.error(
                "The server's Signal daemon would not list its accounts (%s); "
                "going on with account %s as configured",
                exc,
                self._logged_account(),
            )
            self._use_account(self._config.account, self._config.number)
            return True
        found = find_account(accounts, self._config.account) or self._renumbered(
            accounts
        )
        if found is None:
            if self._config.shared:
                logger.error(
                    "The server's Signal daemon does not have account %s; its "
                    "operator is told by the health check",
                    self._logged_account(),
                )
                self._use_account(self._config.account, self._config.number)
                return True
            self._session = None
            await self._account_missing()
            return False
        self._attentions.pop("link_again", None)
        self._use_account(found.aci, found.number or self._config.number)
        await self._daemon_answered(has_account=True)
        return True

    def _renumbered(self, accounts: list[SignalAccount]) -> SignalAccount | None:
        """An own connection entered by its number, whose phone has moved to
        a new number: the account its phone confirmed (`adapter_state`),
        found on the daemon by its ACI under the new number. A number found
        under another account is that account, as `_use_account` says."""
        if self._config.shared or not E164.fullmatch(self._config.account):
            return None
        stored = self.adapter_state.get("confirmation")
        if not isinstance(stored, Mapping) or not stored.get("confirmed_at"):
            return None
        aci = stored.get("account")
        found = find_account(accounts, aci) if isinstance(aci, str) else None
        if found is None or found.number is None:
            return None
        if found.number != self._number:
            logger.warning(
                "Signal account %s has a new phone number; going on under it, "
                "though the connection still names the old one",
                found.aci,
            )
        return found

    def _use_account(self, aci: str, number: str | None) -> None:
        """Use `aci` from now on. An own connection named by its number can
        find that number under another account than before: that account is
        new to Switch, so it is confirmed from its phone again before
        anything it receives is relayed, and nothing learned of the old one
        is kept."""
        assert self._daemon is not None
        resolved = normalize_aci(aci) or aci
        if self._aci is not None and resolved != self._aci:
            logger.warning(
                "The Signal account bridge %s names is now %s on the daemon, not "
                "%s; nothing is relayed until its phone confirms it",
                self._bridge_id,
                resolved,
                self._aci,
            )
            self._confirmed = False
            self._confirmation_loaded = False
            self._swept = False
            self._contacts = None
            self._recipients.clear()
            self._groups.clear()
            self._admitted.clear()
            self._left.clear()
        self._aci = resolved
        self._number = number
        self._session = self._daemon.for_account(self._aci)

    async def _find_lost_account(self, *, every: float) -> None:
        """An own connection with no account yet looks for it on the daemon
        again, at most once per `every` seconds: a quiet copy has no stream
        to find it for it, and nothing it sends works until it has. What the
        daemon raises is raised."""
        if (
            self._session is not None
            or self._config.shared
            or self._config.pre_v5
            or self._daemon is None
        ):
            return
        now = time.monotonic()
        if self._looked_at is not None and now - self._looked_at < every:
            return
        self._looked_at = now
        await self._resolve_account()

    def _look_for_account_soon(self) -> None:
        """An own connection looks on the daemon, in the background and at
        most every `RELINK_CHECK_SECONDS`, for whether it still has the
        account, or has it again: what the next `attention` says, in every
        copy, including one that has no stream to tell it."""
        if self._config.shared or self._config.pre_v5 or self._daemon is None:
            return
        now = time.monotonic()
        if self._looked_at is not None and now - self._looked_at < RELINK_CHECK_SECONDS:
            return
        self._looked_at = now
        self._spawn(self._look_for_account())

    async def _look_for_account(self) -> None:
        try:
            await self._resolve_account()
        except (SignalDaemonError, httpx.HTTPError, OutboundURLRefused) as exc:
            logger.warning(
                "Could not look for Signal account %s on its daemon: %r",
                self._logged_account(),
                exc,
            )
        except Exception:
            logger.exception(
                "Looking for Signal account %s on its daemon failed",
                self._logged_account(),
            )

    async def _account_missing(self) -> None:
        """An own connection's daemon has lost the account: unlinked from the
        phone, or its files gone."""
        if self._config.shared:
            logger.error(
                "The server's Signal daemon says account %s does not exist; its "
                "operator is told by the health check",
                self._logged_account(),
            )
            return
        self._attentions["link_again"] = (
            f"Your signal-cli daemon no longer has the Signal account "
            f"{self._config.account}: it was unlinked from the phone, or its "
            "data is gone. Link the phone to the daemon again (Signal → "
            "Settings → Linked devices), then restart this connection."
        )
        logger.warning(
            "Own signal-cli daemon no longer has account %s", self._logged_account()
        )
        await self._daemon_answered(has_account=False)

    async def _daemon_answered(self, *, has_account: bool) -> None:
        """An own daemon answered whether it has the account, so it takes
        Switch's secret and Host, and a note saying it doesn't is wrong now.
        Without the account, linking it again (`link_again`) is the one thing
        to do and the stream can't open until then, so no note about the
        stream stands beside it and its failures start over. With it, whether
        the stream works is the stream's to show (`_stream_open`): the
        daemon answering a call says nothing about its event stream. A stream
        that stopped stays said. Kept by the listening copy, which stores
        what quiet copies say."""
        if self._config.shared or not self._listening:
            return
        if not has_account:
            self._stream_failures = 0
        stale = (
            {"unauthorized", "host_refused"}
            if has_account
            else {"unauthorized", "host_refused", "unreachable", "silent"}
        )
        stored = self.adapter_state.get("stream_trouble")
        if self._stream_trouble in stale or (
            self._stream_trouble is None and stored in stale
        ):
            logger.info(
                "Own signal-cli daemon answered for account %s; its stream is no "
                "longer said to be %s",
                self._logged_account(),
                self._stream_trouble or stored,
            )
            await self._set_stream_trouble(None)

    def _logged_account(self) -> str:
        """The account as the log names it: by its ACI, never by its phone
        number. An own connection entered by its number that hasn't found
        its ACI yet is named by its bridge."""
        if self._aci is not None:
            return self._aci
        return normalize_aci(self._config.account) or (
            f"{redact_numbers(self._config.account)} of bridge {self._bridge_id}"
        )

    # ── The confirmation ─────────────────────────────────────────────────────

    async def _load_confirmation(self) -> None:
        """Run if the phone confirmed this account; otherwise make a code for
        it to send, and stay paused until it does. An own daemon's account
        with no phone at all is confirmed as it is (`_only_on_signal_cli`).
        Nothing is taken from it once the account changed while it ran
        (`_use_account`): that one is loaded afresh."""
        aci = self._aci
        stored = self.adapter_state.get("confirmation")
        if (
            isinstance(stored, Mapping)
            and stored.get("account") == aci
            and isinstance(stored.get("code"), str)
        ):
            confirmation: dict[str, object] = dict(stored)
        else:
            confirmation = {
                "code": f"{secrets.randbelow(1_000_000):06d}",
                "account": aci,
                "issued_at": datetime.now(UTC).isoformat(),
                "confirmed_at": None,
            }
        if not confirmation.get("confirmed_at") and await self._only_on_signal_cli():
            confirmation["confirmed_at"] = datetime.now(UTC).isoformat()
            logger.info(
                "Signal account %s is registered on signal-cli itself, with no "
                "other device to send a code from; taken as confirmed",
                aci,
            )
        if self._aci != aci:
            return
        if confirmation != stored:
            await self._save_state(confirmation=confirmation)
        if self._aci != aci:
            return
        self._confirmed = bool(confirmation.get("confirmed_at"))
        self._confirmation_loaded = True

    async def _only_on_signal_cli(self) -> bool:
        """Whether an own connection's account has no device but signal-cli:
        registered on signal-cli itself, with no phone and nothing linked.
        Nothing can send such an account the code, since signal-cli is never
        handed what it sends itself, and there is no one's personal phone in
        it for the code to protect. Never for the official app, whose
        accounts are always linked from a phone. A daemon that won't say is
        taken to have a phone."""
        if self._config.shared:
            return False
        assert self._session is not None
        try:
            devices = await self._session.call("listDevices", {})
        except (SignalDaemonError, httpx.HTTPError) as exc:
            logger.warning(
                "Could not ask signal-cli which devices Signal account %s has (%s); "
                "it waits for the code from its phone",
                self._aci,
                exc,
            )
            return False
        return (
            isinstance(devices, list)
            and len(devices) == 1
            and isinstance(devices[0], Mapping)
            and devices[0].get("id") == 1
        )

    def _awaited_confirmation(self) -> Mapping[str, object] | None:
        """The stored confirmation this account still waits on: a code the
        phone hasn't sent yet. None once it has, before a code is made, and
        for a connection from an earlier release, which waits on something
        else. Read from `adapter_state`, never this copy's memory, so a
        quiet copy handed the stored state (`observe_adapter_state`) says
        what the listening copy says."""
        if self._config.pre_v5 or self._aci is None:
            return None
        stored = self.adapter_state.get("confirmation")
        if (
            not isinstance(stored, Mapping)
            or stored.get("account") != self._aci
            or not isinstance(stored.get("code"), str)
            or stored.get("confirmed_at")
        ):
            return None
        return stored

    def _confirmation_overdue(self, awaited: Mapping[str, object] | None) -> str | None:
        if awaited is None or not self._config.shared:
            return None
        try:
            issued_at = datetime.fromisoformat(str(awaited.get("issued_at")))
        except ValueError:
            return None
        if datetime.now(UTC) - issued_at < CONFIRMATION_DEADLINE:
            return None
        return (
            "This Signal account wasn't confirmed from its phone within a day, "
            "so Switch has deleted its copy of the account, or soon will. "
            "Disconnect Signal and connect it again to start over."
        )

    async def _confirm_if_code(self, sent: Mapping[str, object]) -> None:
        """A message the phone sent to itself carrying the code confirms it."""
        if self._confirmed:
            return
        destination = sent.get("destinationUuid") or sent.get("destination")
        if not isinstance(destination, str) or (
            normalize_aci(destination) or destination
        ) not in (self._aci, self._number):
            return
        stored = self.adapter_state.get("confirmation")
        if not isinstance(stored, Mapping) or stored.get("account") != self._aci:
            return
        text = sent.get("message")
        if not isinstance(text, str) or text.strip() != stored.get("code"):
            return
        await self._save_state(
            confirmation={**stored, "confirmed_at": datetime.now(UTC).isoformat()}
        )
        self._confirmed = True
        logger.info("Signal account %s confirmed from its phone", self._aci)
        self._schedule_sweep()

    # ── The stream ───────────────────────────────────────────────────────────

    async def _listen(self) -> None:
        """Hold the account's stream open, reconnecting with backoff, from
        after the last event handled, while this process surely holds the
        bridge (`_until_held`). What keeps it from opening is said on the
        connection (`_stream_failed`) until it opens again."""
        carried = self.adapter_state.get("stream_trouble")
        if carried in ("unauthorized", "host_refused", "unreachable", "silent"):
            self._stream_trouble = carried
        await self._save_stream_trouble()
        backoff = self.first_backoff_seconds
        while True:
            self._stream_opened = False
            try:
                await self._until_clear_to_read()
                if self._session is None and not await self._resolve_account():
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, self.max_backoff_seconds * 10)
                    continue
                session = self._session
                if session is None:
                    continue
                if not self._confirmation_loaded:
                    try:
                        await self._load_confirmation()
                    except Exception:
                        logger.exception(
                            "Could not save a confirmation code for Signal account "
                            "%s; trying again",
                            self._aci,
                        )
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 2, self.max_backoff_seconds)
                        continue
                    # Looking for the account in the background
                    # (`_look_for_account_soon`) may have dropped or
                    # replaced the session meanwhile.
                    if self._session is not session:
                        continue
                if not self.still_holds():
                    continue
                if self._confirmed:
                    self._schedule_sweep()
                async with contextlib.aclosing(
                    session.events(self._last_event_id)
                ) as events:
                    await self._read_stream(events)
            except asyncio.CancelledError:
                raise
            except SignalDaemonError as exc:
                logger.warning("Signal event stream failed: %s", exc)
                if exc.code == 400 and not self._config.shared:
                    self._session = None
                    await self._account_missing()
                else:
                    await self._stream_failed(exc)
            except SignalStreamSilent as exc:
                logger.warning(
                    "Signal event stream for %s sent nothing, not even a "
                    "keepalive, for %.0f s; taking it for dead and opening it again",
                    self._aci,
                    STREAM_READ_TIMEOUT,
                )
                await self._stream_failed(exc)
            except (httpx.HTTPError, OutboundURLRefused) as exc:
                logger.warning("Signal event stream dropped: %r", exc)
                await self._stream_failed(exc)
            if self._stream_opened:
                backoff = self.first_backoff_seconds
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self.max_backoff_seconds)

    async def _read_stream(self, events: AsyncIterator[SignalEvent]) -> None:
        """Handle the stream's events until it ends, or until it is closed
        because this process no longer surely holds the bridge, or the
        account it is for is gone or has changed. Those are checked between
        events as well: an idle stream carries only keepalives, which never
        reach here, and would otherwise stay open on them for good."""
        account = self._aci
        opened_at = time.monotonic()
        checked_at = opened_at
        reading = asyncio.create_task(_next_event(events))
        try:
            while True:
                await asyncio.wait({reading}, timeout=self.hold_check_seconds)
                if not self.still_holds():
                    logger.warning(
                        "Closing the Signal event stream for %s: this process no "
                        "longer surely holds the bridge. It is read again from "
                        "the last event handled once it does",
                        account,
                    )
                    return
                if self._session is None or self._aci != account:
                    logger.warning(
                        "Closing the Signal event stream for %s: the daemon no "
                        "longer has that account",
                        account,
                    )
                    return
                if not reading.done():
                    now = time.monotonic()
                    if (
                        not self._stream_opened
                        and now - opened_at >= self.stream_settles_seconds
                    ):
                        await self._stream_open()
                    if (
                        not self._config.shared
                        and now - checked_at >= self.account_check_seconds
                    ):
                        checked_at = now
                        await self._check_account(account)
                    continue
                event = reading.result()
                if event is None:
                    logger.warning("Signal event stream ended; reconnecting")
                    return
                await self._stream_open()
                try:
                    await self._handle_event(event)
                except Exception:
                    logger.exception("Failed to handle Signal event %s", event.id)
                self._note_position(event.id)
                reading = asyncio.create_task(_next_event(events))
        finally:
            reading.cancel()
            await asyncio.gather(reading, return_exceptions=True)

    async def _check_account(self, account: str | None) -> None:
        """Ask an own daemon whether it still has the account an open stream
        is for (`_resolve_account`, which drops the session when it is gone,
        and the stream with it). After the phone unlinks the device,
        signal-cli keeps the stream going on keepalives, and only its account
        list says the account is gone. Its answer says nothing of whether the
        stream works, which only the stream shows (`_stream_open`). A failure
        to ask is logged and the stream left open."""
        try:
            await self._resolve_account()
        except (SignalDaemonError, httpx.HTTPError, OutboundURLRefused) as exc:
            logger.warning(
                "Could not ask the Signal daemon whether it still has account %s: %r",
                account,
                exc,
            )

    async def _stream_failed(self, exc: Exception) -> None:
        """A try to open or read the stream failed. A refused secret or Host
        is said at once; anything else once it has failed
        `stream_failures_before_attention` times running, as the last
        failure has it: a stream that was answered and then sent nothing
        (`SignalStreamSilent`) is not a daemon Switch can't reach."""
        self._stream_failures += 1
        if isinstance(exc, SignalDaemonUnauthorized):
            await self._set_stream_trouble("unauthorized")
        elif isinstance(exc, SignalHostRefused):
            await self._set_stream_trouble("host_refused")
        elif self._stream_failures >= self.stream_failures_before_attention:
            await self._set_stream_trouble(
                "silent" if isinstance(exc, SignalStreamSilent) else "unreachable"
            )

    async def _stream_open(self) -> None:
        """The stream carried an event, or stayed open long enough to count
        as open (`stream_settles_seconds`): only the stream itself says it
        works. On the official app it opened only once this connection's
        install held the account (`_until_installed`), which is stored again
        here for a save of it that failed."""
        self._stream_opened = True
        self._stream_failures = 0
        if self._stream_trouble is not None:
            logger.info(
                "The Signal event stream for %s is open again",
                self._logged_account(),
            )
        await self._set_stream_trouble(None)
        if self._config.shared:
            await self._save_install_missing(False)

    async def _set_stream_trouble(self, trouble: str | None) -> None:
        if trouble != self._stream_trouble:
            self._stream_trouble = trouble
            if trouble is not None:
                logger.error(
                    "The Signal event stream for %s can't be opened (%s); nothing "
                    "sent to the account reaches Switch until it is. Trying again",
                    self._logged_account(),
                    trouble,
                )
        await self._save_stream_trouble()

    async def _save_stream_trouble(self) -> None:
        """Store what keeps the stream from working, when it isn't what is
        stored already, for quiet copies to say (`_stream_note`). Only while
        the bridge is surely held. A save that fails is logged, and made at
        the stream's next change."""
        trouble = self._stream_trouble
        if (
            self.adapter_state.get("stream_trouble") == trouble
            or not self.still_holds()
        ):
            return
        try:
            await self._save_state(stream_trouble=trouble)
        except Exception:
            logger.exception(
                "Could not save the Signal event stream's state for %s",
                self._logged_account(),
            )

    def _stream_note(self) -> str | None:
        """What keeps the stream from working, as the listening copy knows
        it; a quiet copy reads it from the state the holder stored. A shared
        connection's daemon is the operator's, so there only a stream that
        stopped is said."""
        trouble = (
            self._stream_trouble
            if self._listening
            else self.adapter_state.get("stream_trouble")
        )
        if not isinstance(trouble, str) or (
            self._config.shared and trouble != "stopped"
        ):
            return None
        return _STREAM_NOTES.get(trouble)

    async def _until_clear_to_read(self) -> None:
        """Wait until this process surely holds the bridge (`_until_held`)
        and, on the official app, its install holds the account
        (`_until_installed`), both in one go: waiting on the install can
        outlast the hold, so the hold is asked again after it."""
        while True:
            await self._until_held()
            await self._until_installed()
            if self.still_holds():
                return

    async def _until_held(self) -> None:
        """Wait, with no stream open, until this process surely holds the
        bridge. signal-cli takes an account's messages off Signal's servers,
        and acknowledges them, only while a stream for it is open
        (`--receive-mode on-connection`): a stream kept open here while
        another process may hold the bridge would take messages this one
        must not act on, and nobody would have them. With it closed they
        wait on Signal's servers, or in signal-cli's buffer for the next
        stream, which asks from after the last event handled."""
        if self.still_holds():
            return
        logger.warning(
            "Not opening the Signal event stream for %s until this process "
            "surely holds the bridge again",
            self._logged_account(),
        )
        wait = self.first_backoff_seconds
        while not self.still_holds():
            await asyncio.sleep(wait)
            wait = min(wait * 2, self.max_backoff_seconds)
        logger.info(
            "This process surely holds the bridge again; opening the Signal event "
            "stream for %s",
            self._logged_account(),
        )

    async def _until_installed(self) -> None:
        """Wait, with no stream open, while a connection on the official app
        does not hold its account: its install ended, or another
        connection's install holds the account now. A bridge can outlive
        its install, when removing it fails after the install has ended, and
        the account can come back under the same ACI, linked into another
        workspace: a stream opened then would read that workspace's
        messages. A failure to ask opens no stream either."""
        if not self._config.shared:
            return
        self._require_install_check()
        wait = self.first_backoff_seconds
        while True:
            try:
                holder = await self._account_holder()
            except Exception:
                logger.exception(
                    "Could not read whether bridge %s still holds Signal account "
                    "%s; not opening its stream until it can",
                    self._bridge_id,
                    self._logged_account(),
                )
            else:
                if holder == "this_connection":
                    self._attentions.pop("not_installed", None)
                    await self._save_install_missing(False)
                    return
                if "not_installed" not in self._attentions:
                    logger.warning(
                        "Not reading Signal account %s for bridge %s: %s",
                        self._logged_account(),
                        self._bridge_id,
                        "no install holds it"
                        if holder in ("nobody", "deleting")
                        else "another connection's install holds it",
                    )
                self._attentions["not_installed"] = _NOT_INSTALLED
                await self._save_install_missing(True)
            await asyncio.sleep(wait)
            wait = min(wait * 2, self.max_backoff_seconds)

    async def _save_install_missing(self, missing: bool) -> None:
        """Store whether this connection's install no longer holds its
        account, when it isn't what is stored already, for quiet copies to
        say (`attention`). Only while the bridge is surely held. A save that
        fails is logged, and made again at the next ask, or, for one that
        found the install back, as the stream carries an event or settles
        (`_stream_open`)."""
        if (
            bool(self.adapter_state.get("install_missing")) == missing
            or not self.still_holds()
        ):
            return
        try:
            await self._save_state(install_missing=missing)
        except Exception:
            logger.exception(
                "Could not save whether bridge %s still holds Signal account %s",
                self._bridge_id,
                self._logged_account(),
            )

    def _stored_position(self) -> str | None:
        position = self.adapter_state.get("last_event_id")
        return position if isinstance(position, str) else None

    def set_adapter_state(self, state: Mapping[str, object] | None) -> None:
        super().set_adapter_state(state)
        self._last_event_id = self._stored_position()
        self._saved_event_id = self._last_event_id

    def _note_position(self, event_id: str | None) -> None:
        if event_id is None:
            return
        self._last_event_id = event_id
        if self._position_task is None or self._position_task.done():
            wait = max(
                0.0, self.position_save_seconds - (time.monotonic() - self._saved_at)
            )
            self._position_task = asyncio.create_task(self._save_position_after(wait))

    async def _save_position_after(self, wait: float) -> None:
        """Save the position after `wait`, and again, `position_save_seconds`
        apart, for as long as it moved on while the last save was under way:
        an event noted then found this task running and started no other."""
        await asyncio.sleep(wait)
        while self._position_unsaved():
            await self._save_position()
            if self._position_unsaved():
                await asyncio.sleep(self.position_save_seconds)

    def _position_unsaved(self) -> bool:
        return (
            self._last_event_id != self._saved_event_id
            and self._holds is not None
            and self.still_holds()
        )

    async def _save_position(self) -> None:
        if not self._position_unsaved():
            return
        position = self._last_event_id
        try:
            await self._save_state(last_event_id=position)
        except Exception:
            logger.exception("Could not save the Signal stream position")
            return
        self._saved_event_id = position
        self._saved_at = time.monotonic()

    async def _save_state(self, **changes: object) -> None:
        await self.update_adapter_state(changes)

    # ── Events ───────────────────────────────────────────────────────────────

    async def _handle_event(self, event: SignalEvent) -> None:
        account = normalize_aci(event.account) or event.account
        if account not in (self._aci, self._number) and not await self._renumbered_to(
            account
        ):
            logger.error(
                "Dropping a Signal event for another account on the stream of "
                "%s: signal-cli should never send one",
                self._aci,
            )
            return
        if event.exception is not None:
            logger.warning(
                "signal-cli could not read a message for %s: %s",
                self._aci,
                event.exception.get("type") or "unknown error",
            )
            return
        envelope = event.envelope
        if envelope is None:
            return
        raw_source = envelope.get("sourceUuid")
        source = normalize_aci(raw_source) if isinstance(raw_source, str) else None
        if source is None:
            return
        if source == self._aci:
            sync = envelope.get("syncMessage")
            sent = sync.get("sentMessage") if isinstance(sync, Mapping) else None
            if isinstance(sent, Mapping):
                await self._confirm_if_code(sent)
            return
        if not self._confirmed:
            return
        data = envelope.get("dataMessage")
        if isinstance(data, Mapping):
            await self._on_data(envelope, data, source)
            return
        edit = envelope.get("editMessage")
        if isinstance(edit, Mapping):
            await self._on_edit(edit, source)
            return
        call = envelope.get("callMessage")
        if isinstance(call, Mapping) and call.get("offerMessage") is not None:
            await self._tell_caller(source)

    async def _renumbered_to(self, account: str) -> bool:
        """Whether the account now has the number `account`: its phone moved
        to a new number, and signal-cli names an account's events by its
        number. The stream is opened by the account's ACI, so the daemon is
        asked which number that ACI has now, and it is taken on."""
        if self._daemon is None or self._aci is None or not E164.fullmatch(account):
            return False
        try:
            accounts = await self._daemon.list_accounts()
        except (SignalDaemonError, httpx.HTTPError) as exc:
            logger.warning(
                "Could not ask the Signal daemon which number account %s has now: %s",
                self._aci,
                exc,
            )
            return False
        found = find_account(accounts, self._aci)
        if found is None or found.number != account:
            return False
        logger.warning(
            "Signal account %s has a new phone number; going on under it", self._aci
        )
        self._number = account
        return True

    async def _on_data(
        self, envelope: Mapping[str, object], data: Mapping[str, object], source: str
    ) -> None:
        group = data.get("groupInfo")
        group_id = group.get("groupId") if isinstance(group, Mapping) else None
        channel_id = (
            f"{GROUP_PREFIX}{group_id}" if isinstance(group_id, str) else source
        )
        if isinstance(group, Mapping) and isinstance(group_id, str):
            if group.get("type") == "UPDATE":
                await self._group_changed(group_id, source)
            elif not await self._group_admitted(group_id, source):
                return
            if group_id in self._left or not self._is_known_channel(channel_id):
                return
        timestamp = data.get("timestamp") or envelope.get("timestamp")
        if not isinstance(timestamp, int):
            return
        ref = f"{timestamp}:{source}"

        if await self._relay_takeback(channel_id, source, data):
            return
        if _sent_at(timestamp) < datetime.now(UTC) - _STALE_AFTER:
            if _has_content(data):
                self._count_stale(channel_id)
            return
        name = await self._name_of(source)
        handle = self._remember(source, name)
        if _expires(data):
            await self._tell_disappearing(channel_id, source)
        if data.get("isExpirationUpdate"):
            return
        reaction = data.get("reaction")
        if isinstance(reaction, Mapping):
            await self._relay_reaction(channel_id, source, reaction)
            return
        vote = data.get("pollVote")
        if isinstance(vote, Mapping):
            await self._on_vote(channel_id, source, handle, name, vote)
            return
        if (
            data.get("pinMessage") is not None
            or data.get("unpinMessage") is not None
            or isinstance(data.get("pollTerminate"), Mapping)
        ):
            return
        if data.get("viewOnce"):
            await self._tell_member(
                "view_once",
                source,
                "Switch doesn't relay view-once messages, so the agents didn't "
                "see that one. Send it as an ordinary message instead.",
                ref,
            )
            return
        if not _has_content(data) and not data.get("message"):
            return

        text = self._text_of(data)
        channel_type: ChannelType = "channel_private" if group_id else "lobby"
        channel_name = (
            self._groups[group_id].name
            if isinstance(group_id, str) and group_id in self._groups
            else (group.get("groupName") if isinstance(group, Mapping) else None)
        )
        if not isinstance(group_id, str):
            channel_name = name or handle
        quote = data.get("quote")
        root_id = _quote_ref(quote)
        parsed = _parse_command(text.strip()) if not data.get("attachments") else None
        if parsed is not None and self._on_command is not None:
            command, args = parsed
            await self._on_command(
                InboundCommand(
                    channel_id=channel_id,
                    channel_type=channel_type,
                    sender_id=source,
                    sender_name=handle,
                    command=command,
                    args=args,
                    message_ref=ref,
                    root_id=root_id,
                    channel_name=channel_name
                    if isinstance(channel_name, str)
                    else None,
                )
            )
            return
        if self._on_message is None:
            logger.error("Signal message arrived before the bridge started; dropped")
            return
        pending, failures = _pending_files(data)
        mentions = data.get("mentions")
        mentioned = isinstance(mentions, list) and any(
            isinstance(m, Mapping) and str(m.get("uuid", "")).lower() == self._aci
            for m in mentions
        )
        await self._on_message(
            InboundMessage(
                channel_id=channel_id,
                channel_type=channel_type,
                sender_id=source,
                sender_name=handle,
                content=text,
                message_ref=ref,
                root_id=root_id,
                channel_name=channel_name if isinstance(channel_name, str) else None,
                pending_files=pending,
                attachment_failures=failures,
                self_mention_token=self._aci if mentioned else None,
                replies_to_app=isinstance(quote, Mapping)
                and str(quote.get("authorUuid", "")).lower() == self._aci,
            )
        )

    def _text_of(self, data: Mapping[str, object]) -> str:
        text = data.get("message")
        body = text if isinstance(text, str) else ""
        mentions = data.get("mentions")
        if isinstance(mentions, list) and body:
            body = write_mentions(
                body,
                [m for m in mentions if isinstance(m, Mapping)],
                self._mention_name,
            )
        if isinstance(data.get("sticker"), Mapping):
            body = f"{body}\n(sticker)" if body else "(sticker)"
        poll = data.get("pollCreate")
        if isinstance(poll, Mapping):
            raw = poll.get("options")
            options = [str(o) for o in raw if o] if isinstance(raw, list) else []
            listed = "\n".join(f"{i}. {o}" for i, o in enumerate(options, start=1))
            body = f"📊 {poll.get('question') or 'Poll'}\n{listed}".strip()
        return body

    def _mention_name(self, aci: str | None) -> str:
        if aci is not None and aci.lower() == self._aci:
            return "Switch"
        if aci is not None and aci.lower() in self._handles:
            return self._handles[aci.lower()]
        return "someone"

    async def _on_edit(self, edit: Mapping[str, object], source: str) -> None:
        target = edit.get("targetSentTimestamp")
        data = edit.get("dataMessage")
        if not isinstance(target, int) or not isinstance(data, Mapping):
            return
        group = data.get("groupInfo")
        group_id = group.get("groupId") if isinstance(group, Mapping) else None
        channel_id = (
            f"{GROUP_PREFIX}{group_id}" if isinstance(group_id, str) else source
        )
        if not self._is_known_channel(channel_id):
            return
        await self.report_message_edited(
            channel_id, f"{target}:{source}", self._text_of(data)
        )

    async def _relay_reaction(
        self, channel_id: str, source: str, reaction: Mapping[str, object]
    ) -> None:
        """For usage telemetry only."""
        author = reaction.get("targetAuthorUuid")
        target = reaction.get("targetSentTimestamp")
        emoji = reaction.get("emoji")
        if not isinstance(author, str) or not isinstance(target, int) or not emoji:
            return
        await self.report_reaction(
            channel_id,
            f"{target}:{author.lower()}",
            sender_id=source,
            reaction=str(emoji),
            custom=False,
            added=not reaction.get("isRemove"),
        )

    async def _relay_takeback(
        self, channel_id: str, source: str, data: Mapping[str, object]
    ) -> bool:
        """Report a delete for everyone, or a group admin's delete, however
        late it arrives: unlike a message, a takeback that waited out a long
        stop still has to take the room's copy away. Whether it was one."""
        deleted = data.get("remoteDelete")
        if isinstance(deleted, Mapping):
            target = deleted.get("timestamp") or deleted.get("targetTimestamp")
            if isinstance(target, int):
                await self.report_message_deleted(channel_id, f"{target}:{source}")
            return True
        admin_delete = data.get("adminDelete")
        if isinstance(admin_delete, Mapping):
            await self._on_admin_delete(channel_id, admin_delete)
            return True
        return False

    async def _on_admin_delete(
        self, channel_id: str, delete: Mapping[str, object]
    ) -> None:
        """A group admin deleted someone's message for everyone."""
        author = delete.get("targetAuthorUuid")
        target = delete.get("targetSentTimestamp") or delete.get("targetTimestamp")
        if isinstance(author, str) and isinstance(target, int):
            await self.report_message_deleted(channel_id, f"{target}:{author.lower()}")

    async def _on_vote(
        self,
        channel_id: str,
        source: str,
        handle: str,
        name: str | None,
        vote: Mapping[str, object],
    ) -> None:
        """A vote on one of this account's polls answers its card, as a tap
        on a button would. The first choice counts; taking a vote back says
        nothing."""
        author = vote.get("authorUuid")
        target = vote.get("targetSentTimestamp")
        indexes = vote.get("optionIndexes")
        if not isinstance(author, str) or author.lower() != self._aci:
            return
        if not isinstance(target, int) or not isinstance(indexes, list) or not indexes:
            return
        index = indexes[0]
        if not isinstance(index, int) or index < 0:
            return
        poll_ref = f"{target}:{self._aci}"
        poll = self._polls.get(poll_ref)
        if poll is not None and poll.channel_id != channel_id:
            logger.warning(
                "Ignoring a vote on Signal poll %s from another chat", poll_ref
            )
            return
        if self._on_interaction is None:
            logger.error("Signal vote arrived before the bridge started; dropped")
            return
        position = index + 1
        await self._on_interaction(
            InboundInteraction(
                channel_id=channel_id,
                sender_id=source,
                sender_name=handle,
                sender_display_name=name or handle,
                action_id=(
                    position_action(position) if poll is not None else PICKS_ACTION
                ),
                value=poll.token if poll is not None else "",
                picked=[str(position)],
                message_ref=poll_ref,
                thread_ref=poll_ref,
                interaction_id=f"{poll_ref}:{source}:{vote.get('voteCount')}",
            )
        )

    async def _tell_caller(self, source: str) -> None:
        await self._tell_member(
            "call",
            source,
            "Agents can't take calls on Signal. Send a message instead.",
            None,
        )

    async def _tell_member(
        self, what: str, source: str, markdown: str, quoting: str | None
    ) -> None:
        """Tell `source`, in their direct chat, that Switch can't relay
        `what` they sent: at most once a day for each `what`, and only to a
        linked member, whom Switch already serves. Anyone else may be a
        stranger, and Signal counts every message to a new contact against
        the account, which on the official app is every workspace's: a
        stranger hears only the core's lobby notice, under its cap."""
        key = (what, source)
        now = time.monotonic()
        told = self._told_at.get(key)
        if told is not None and now - told < _TELL_EVERY_SECONDS:
            return
        if not await self.is_linked_member(source):
            return
        self._told_at[key] = now
        await self._reply_quietly(source, markdown, quoting)

    async def _tell_disappearing(self, channel_id: str, source: str) -> None:
        """Say once in a chat that disappearing messages don't disappear from
        Switch: in a group with a room, or in a linked member's direct chat.
        Never to a stranger (`_tell_member`). The chats told are kept as
        `_told_mark`s, never their ids: a direct chat's id is the person's
        ACI, which the bridge's row would keep past their erasure."""
        told = self.adapter_state.get("disappearing_told")
        told_list = (
            [c for c in told if isinstance(c, str) and _TOLD_MARK.fullmatch(c)]
            if isinstance(told, list)
            else []
        )
        mark = self._told_mark(channel_id)
        if mark in told_list:
            return
        if _group_id(channel_id) is not None:
            if not self._is_bridged(channel_id):
                return
        elif not await self.is_linked_member(source):
            return
        await self._reply_quietly(
            channel_id,
            "This chat has disappearing messages on. Switch keeps a copy of "
            "what's relayed to it, so those messages don't disappear from "
            "Switch.",
            None,
        )
        try:
            await self._save_state(disappearing_told=[*told_list, mark][-_TOLD_KEPT:])
        except Exception:
            logger.exception(
                "Could not remember that Signal chat %s was told", channel_id
            )

    def _told_mark(self, channel_id: str) -> str:
        """A chat's id hashed with this bridge's id as the key: the same chat
        gives the same mark on this bridge, and a mark gives back no chat id."""
        if self._bridge_id is None:
            raise RuntimeError("set_bridge_id was not called before start")
        return hmac.new(
            self._bridge_id.encode(), channel_id.encode(), hashlib.sha256
        ).hexdigest()[:32]

    def _count_stale(self, channel_id: str) -> None:
        self._stale[channel_id] = self._stale.get(channel_id, 0) + 1
        if self._stale[channel_id] == 1:
            self._spawn(self._tell_stale(channel_id))

    async def _tell_stale(self, channel_id: str) -> None:
        await asyncio.sleep(self.stale_notice_after_seconds)
        count = self._stale.pop(channel_id, 0)
        if not count or not self._is_bridged(channel_id):
            return
        try:
            await self.admin_message(
                channel_id,
                f"{count} message{'' if count == 1 else 's'} sent here more than "
                "7 days ago arrived only now, and weren't relayed to Switch. "
                "Send again anything that still needs an answer.",
            )
        except Exception:
            logger.exception(
                "Could not tell Signal chat %s that %d old messages weren't relayed",
                channel_id,
                count,
            )

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _is_known_channel(self, channel_id: str) -> bool:
        """Whether a group's messages are relayed: one bridged, or brought in
        by a linked member on this run. Every direct chat is."""
        group_id = _group_id(channel_id)
        if group_id is None:
            return True
        return group_id in self._admitted or self._is_bridged(channel_id)

    def _is_bridged(self, channel_id: str) -> bool:
        if self._bridged_channels is None:
            raise RuntimeError(
                "The Signal adapter was started without the core's bridged "
                "channels (set_member_sync_hooks), so it can't tell a group "
                "it belongs in from one to leave"
            )
        return channel_id in self._bridged_channel_ids()

    # ── Groups ───────────────────────────────────────────────────────────────

    async def _group_info(self, group_id: str) -> _Group | None:
        await self._find_lost_account(every=RELINK_CHECK_SECONDS)
        result = await self._account_session().call(
            "listGroups", {"groupId": [group_id]}
        )
        if not isinstance(result, list):
            return None
        for item in result:
            if isinstance(item, Mapping) and item.get("id") == group_id:
                return self._read_group(item)
        return None

    def _read_group(self, item: Mapping[str, object]) -> _Group:
        members = _uuids(item.get("members"))
        pending = _uuids(item.get("pendingMembers"))
        return _Group(
            name=str(item.get("name") or "Signal group"),
            members=members - {self._aci or ""},
            member=bool(item.get("isMember")) and self._aci in members,
            pending=self._aci in pending,
        )

    async def _group_changed(self, group_id: str, source: str) -> None:
        """A group update: the account added, invited or removed, or the
        group's members or name changed.

        One that fails on the way (the daemon or the database briefly out)
        leaves the group unsettled rather than decided: a linked member's
        add would otherwise be lost, and the group's next message taken for
        one in a group nobody brought Switch into, and left. Whether to stay
        is decided again then (`_group_admitted`), and at the sweep."""
        try:
            await self._settle_group_change(group_id, source)
        except Exception:
            self._unsettled.setdefault(group_id, source)
            raise
        self._unsettled.pop(group_id, None)

    async def _linked_adder(self, group_id: str, source: str) -> str | None:
        """Of whoever sent this update and whoever sent the one that could
        not be handled (`_unsettled`), the first who is a linked member."""
        for who in dict.fromkeys([self._unsettled.get(group_id, source), source]):
            if await self.is_linked_member(who):
                return who
        return None

    async def _settle_group_change(self, group_id: str, source: str) -> None:
        channel_id = f"{GROUP_PREFIX}{group_id}"
        info = await self._group_info(group_id)
        if info is None:
            return
        if info.pending and not info.member:
            if await self._linked_adder(group_id, source) is not None:
                assert self._session is not None
                await self._session.call("updateGroup", {"groupId": group_id})
                info = await self._group_info(group_id)
                if info is None or not info.member:
                    logger.error(
                        "Accepted the invite to Signal group %s, and signal-cli "
                        "still says the account is not in it",
                        channel_id,
                    )
                    return
            else:
                await self._leave(group_id, "invited by someone who isn't linked")
                return
        previous = self._groups.get(group_id)
        if not info.member:
            self._groups.pop(group_id, None)
            self._admitted.discard(group_id)
            if group_id not in self._left and self._is_bridged(channel_id):
                self._left.add(group_id)
                await self.report_channel_removed(channel_id, deleted=False)
            return
        self._left.discard(group_id)
        if group_id not in self._admitted and not self._is_bridged(channel_id):
            added_by = await self._linked_adder(group_id, source)
            if added_by is None:
                await self._leave(group_id, "added by someone who isn't linked")
                return
            self._admitted.add(group_id)
            self._groups[group_id] = info
            if self._on_app_joined is not None:
                await self._on_app_joined(
                    InboundAppJoin(
                        channel_id=channel_id,
                        channel_type="channel_private",
                        channel_name=info.name,
                        added_by_external_user_id=added_by,
                    )
                )
            return
        if previous is None:
            await self._seen_first(group_id, info)
            return
        self._groups[group_id] = info
        if previous.name != info.name and self._on_channel_named is not None:
            await self._on_channel_named(channel_id, previous.name, info.name)
        for joined in sorted(info.members - previous.members):
            if self._on_user_joined is not None:
                await self._on_user_joined(
                    InboundUserJoin(
                        channel_id=channel_id,
                        channel_type="channel_private",
                        external_user_id=joined,
                        external_username=self._handles.get(joined) or _tag(joined),
                        channel_name=info.name,
                    )
                )
        for left in sorted(previous.members - info.members):
            await self._user_left(
                InboundUserLeave(
                    channel_id=channel_id,
                    external_user_id=left,
                    external_username=self._handles.get(left),
                )
            )

    async def _group_admitted(self, group_id: str, source: str) -> bool:
        """Whether a message in a group is to be relayed; a group the account
        is in without a linked member bringing it in is left. One whose last
        update could not be handled (`_unsettled`) has it handled again
        first."""
        channel_id = f"{GROUP_PREFIX}{group_id}"
        if group_id in self._unsettled and not self._is_known_channel(channel_id):
            await self._group_changed(group_id, self._unsettled[group_id])
            return self._is_known_channel(channel_id)
        if group_id in self._admitted or self._is_bridged(channel_id):
            if group_id not in self._groups:
                info = await self._group_info(group_id)
                if info is not None and info.member and group_id not in self._groups:
                    if self._is_bridged(channel_id):
                        await self._seen_first(group_id, info)
                    else:
                        self._groups[group_id] = info
            return True
        await self._leave(group_id, "no linked member brought Switch into it")
        return False

    async def _seen_first(self, group_id: str, info: _Group) -> None:
        """A group with a room, first seen on this run. Who joined or left it
        and what it was called while Switch wasn't reading are not known, and
        signal-cli sends no update for them later: its room is lined up with
        its members as they are now (`list_channel_members`), and its name
        said as it is now."""
        self._groups[group_id] = info
        channel_id = f"{GROUP_PREFIX}{group_id}"
        self._resync_members([channel_id])
        if self._on_channel_named is None:
            return
        try:
            await self._on_channel_named(channel_id, info.name, info.name)
        except Exception:
            logger.exception(
                "Could not line up the name of Signal group %s with its room; "
                "it is lined up at its next rename",
                channel_id,
            )

    async def _leave(self, group_id: str, why: str) -> None:
        assert self._session is not None
        logger.warning("Leaving Signal group %s: %s", group_id, why)
        self._admitted.discard(group_id)
        self._groups.pop(group_id, None)
        try:
            await self._session.call("quitGroup", {"groupId": group_id})
        except SignalDaemonError as exc:
            logger.error("Could not leave Signal group %s: %s", group_id, exc)

    def _schedule_sweep(self) -> None:
        if self._swept:
            return
        self._swept = True
        self._spawn(self._sweep_groups())

    async def _sweep_groups(self) -> None:
        """Leave every group the account is in that no room is for, once any
        replayed adds have been heard; and learn the bridged ones' members."""
        await asyncio.sleep(self.group_sweep_after_seconds)
        assert self._session is not None
        try:
            result = await self._session.call("listGroups", {})
        except (SignalDaemonError, httpx.HTTPError) as exc:
            logger.error("Could not list the Signal account's groups: %s", exc)
            return
        for item in result if isinstance(result, list) else []:
            if not isinstance(item, Mapping) or not isinstance(item.get("id"), str):
                continue
            group_id = str(item["id"])
            try:
                await self._sweep_group(group_id, self._read_group(item))
            except Exception:
                logger.exception(
                    "Could not sweep Signal group %s; it is looked at again at "
                    "its next message",
                    f"{GROUP_PREFIX}{group_id}",
                )
        await self._synced_contacts()

    async def _sweep_group(self, group_id: str, info: _Group) -> None:
        channel_id = f"{GROUP_PREFIX}{group_id}"
        if not info.member:
            return
        if self._is_bridged(channel_id):
            if group_id not in self._groups:
                await self._seen_first(group_id, info)
            return
        if group_id in self._admitted:
            self._groups.setdefault(group_id, info)
            return
        if group_id in self._unsettled:
            try:
                await self._group_changed(group_id, self._unsettled[group_id])
            except Exception:
                logger.exception(
                    "Could not decide again whether to stay in Signal group "
                    "%s; staying until it can be",
                    channel_id,
                )
            return
        await self._leave(group_id, "found at start with no room for it")

    # ── People ───────────────────────────────────────────────────────────────

    def _remember(self, aci: str, name: str | None) -> str:
        handle = _handle(name, aci)
        previous = self._handles.pop(aci, None)
        if previous is not None and previous != handle:
            self._people.pop(previous, None)
        self._handles[aci] = handle
        self._people[handle] = aci
        while len(self._handles) > _PEOPLE_KEPT:
            _, dropped = self._handles.popitem(last=False)
            self._people.pop(dropped, None)
        return handle

    async def _name_of(self, aci: str) -> str | None:
        """The name a person gave themselves in Signal, their profile name,
        and never one the phone gave them. signal-cli's `sourceName` is the
        nickname the phone's owner set for them, or their name in its
        address book, before their profile name, and either was only ever
        the owner's to see, so it is never read: the profile name comes from
        the account's contacts, or, for anyone not among them when they were
        last read, from signal-cli asked for that one person
        (`_recipient`). None, so the person is known by a tag, where no
        profile name is known or the daemon can't be asked."""
        contacts = await self._synced_contacts()
        if contacts is None:
            return None
        contact = contacts.get(aci)
        if contact is None:
            contact = await self._recipient(aci)
        return _profile_name(contact.profile_name) if contact is not None else None

    async def _synced_contacts(self) -> dict[str, _Contact] | None:
        now = time.monotonic()
        if (
            self._contacts is not None
            and now - self._contacts_at < self.contacts_fresh_seconds
        ):
            return self._contacts
        if self._session is None:
            return None
        if self._contacts_backing_off(now):
            return self._contacts
        try:
            result = await self._session.call("listContacts", {})
        except (SignalDaemonError, httpx.HTTPError) as exc:
            logger.warning("Could not read the Signal account's contacts: %s", exc)
            self._contacts_failed_at = time.monotonic()
            return self._contacts
        self._contacts_failed_at = None
        self._contacts = _contacts_of(result)
        self._contacts_at = now
        return self._contacts

    async def _recipient(self, aci: str) -> _Contact | None:
        """Someone the contacts didn't list when last read, as signal-cli has
        them, asked for alone: it fetches their profile from Signal first.
        Kept for `profile_fresh_seconds`, or for `contacts_retry_seconds`
        when it has no profile name: signal-cli says nothing of a fetch that
        failed, and gives the profile it had, none for someone new. A
        contact saved since is listed with the same profile, so the name
        never comes from the phone."""
        now = time.monotonic()
        kept = self._recipients.get(aci)
        if kept is not None and now - kept[1] < (
            self.profile_fresh_seconds
            if kept[0] is not None and kept[0].profile_name is not None
            else self.contacts_retry_seconds
        ):
            return kept[0]
        if self._session is None or self._contacts_backing_off(now):
            return kept[0] if kept is not None else None
        try:
            result = await self._session.call(
                "listContacts", {"recipient": [aci], "allRecipients": True}
            )
        except (SignalDaemonError, httpx.HTTPError) as exc:
            logger.warning("Could not read a Signal profile: %s", exc)
            self._contacts_failed_at = time.monotonic()
            return kept[0] if kept is not None else None
        self._contacts_failed_at = None
        contact = _contacts_of(result).get(aci)
        self._recipients.pop(aci, None)
        self._recipients[aci] = (contact, now)
        while len(self._recipients) > _PEOPLE_KEPT:
            self._recipients.popitem(last=False)
        return contact

    def _contacts_backing_off(self, now: float) -> bool:
        return (
            self._contacts_failed_at is not None
            and now - self._contacts_failed_at < self.contacts_retry_seconds
        )

    def prime_mention_targets(self, targets: dict[str, str]) -> None:
        for handle, user_id in targets.items():
            if ACI.fullmatch(user_id) and handle not in self._people:
                self._people[handle] = user_id.lower()

    # ── Sending ──────────────────────────────────────────────────────────────

    def _account_session(self) -> SignalAccountSession:
        if self._config.pre_v5:
            raise SignalRefused(
                "This Signal connection was set up by an earlier release",
                reason=(
                    "this Signal connection has to be connected again before "
                    "it sends anything."
                ),
                channel_reachable=False,
                kind="bounded",
                gone=False,
            )
        if self._session is None:
            raise SignalAccountUnavailable(
                "This Signal connection hasn't found its account on the daemon yet"
            )
        return self._session

    async def _call(
        self,
        method: str,
        params: Mapping[str, object],
        *,
        answer_limit: int | None = None,
    ) -> object:
        """A call on the account (`SignalAccountSession.call`). Nothing is
        sent to anyone from an account its phone hasn't confirmed
        (`_refuse_unconfirmed_send`), nor from a shared one this connection
        no longer holds (`_refuse_send_not_held`)."""
        await self._find_lost_account(every=RELINK_CHECK_SECONDS)
        if method in _SENDS:
            self._refuse_unconfirmed_send()
            await self._refuse_send_not_held()
        try:
            result = await self._account_session().call(
                method, params, answer_limit=answer_limit
            )
        except SignalDaemonError as exc:
            if exc.code == INVALID_PARAMS:
                await self._account_missing()
            raise
        # The daemon answered for the account, so it has it again.
        self._attentions.pop("link_again", None)
        return result

    def _refuse_unconfirmed_send(self) -> None:
        """Refuse to send from an account its phone hasn't confirmed: it may
        be someone's personal Signal, linked by mistake, or an account an
        edit just moved the connection to. Only a stored confirmation of
        this very account lets a send through, never the lack of one, nor
        one of the account the connection named before. Read from the
        stored state, which a quiet copy has too. Bounded and not gone, so a room
        is told and stays linked. A connection with no account, or from an
        earlier release, is refused by `_account_session`."""
        if self._config.pre_v5 or self._aci is None:
            return
        stored = self.adapter_state.get("confirmation")
        if (
            isinstance(stored, Mapping)
            and stored.get("account") == self._aci
            and stored.get("confirmed_at")
        ):
            return
        raise SignalRefused(
            f"Signal account {self._aci} hasn't been confirmed from its phone",
            reason=(
                "this Signal account is waiting to be confirmed from its phone, "
                "and Switch sends nothing from it until then."
            ),
            channel_reachable=False,
            kind="bounded",
            gone=False,
        )

    async def _refuse_send_not_held(self) -> None:
        """Refuse to send from a shared connection's account unless its own
        install holds it (`_recent_holder`): a connection left over after
        its install ended would otherwise send from the account once it is
        linked again into another workspace, as that workspace. Bounded and
        not gone, as `_refuse_unconfirmed_send`. One with no account to send
        from is refused by `_account_session`."""
        if not self._config.shared or self._session is None:
            return
        holder = await self._recent_holder()
        if holder == "this_connection":
            return
        raise SignalRefused(
            f"Bridge {self._bridge_id} no longer holds Signal account {self._aci}: "
            + (
                "no install holds it"
                if holder in ("nobody", "deleting")
                else "another connection's install holds it"
            ),
            reason=(
                "this connection's Signal account was disconnected, or another "
                "workspace now holds it, so Switch sends nothing from it here. "
                "Delete this connection under Messaging apps."
            ),
            channel_reachable=False,
            kind="bounded",
            gone=False,
        )

    def _target(self, channel_id: str) -> dict[str, object]:
        group_id = _group_id(channel_id)
        if group_id is not None:
            return {"groupId": group_id}
        if not ACI.fullmatch(channel_id):
            raise SignalRefused(
                f"Signal chat {channel_id} is not named by an ACI",
                reason=(
                    "this chat was linked by phone number by an earlier release. "
                    "The person's next message makes them a chat of their own."
                ),
                channel_reachable=False,
                kind="permanent",
                gone=False,
            )
        return {"recipient": [channel_id.lower()]}

    def _ref(self, timestamp: int) -> str:
        return f"{timestamp}:{self._aci}"

    async def _send_once(
        self,
        channel_id: str,
        method: str,
        params: Mapping[str, object],
        what: str,
    ) -> int:
        """One send-like call; returns its timestamp. A refusal is raised as
        `SignalRefused`, a wait as `SignalThrottled`."""
        try:
            result = await self._call(method, {**self._target(channel_id), **params})
        except SignalDaemonError as exc:
            refusal = refusal_of(
                exc, group=_group_id(channel_id) is not None, what=what
            )
            if isinstance(refusal, SignalThrottled) and refusal.captcha_token:
                self._captcha(refusal.captcha_token)
            if refusal is exc:
                raise
            raise refusal from exc
        except UNSENT_HTTPX_ERRORS as exc:
            raise SignalThrottled(
                f"Couldn't reach the Signal daemon to send {what}: {exc!r}",
                retry_after=TRANSIENT_RETRY_AFTER,
                captcha_token=None,
            ) from exc
        try:
            sent = read_send_result(result)
        except ValueError as exc:
            raise SignalAnswerUnreadable(0, str(exc), None) from exc
        failed = sent.failed
        token = next((r.token for r in failed if r.token), None)
        if token:
            self._captcha(token)
        else:
            self._attentions.pop("captcha", None)
        if failed and _group_id(channel_id) is not None:
            await self._note_partial(channel_id, failed)
        return sent.timestamp

    def _captcha(self, token: str) -> None:
        if self._config.shared:
            self._attentions["captcha"] = (
                "Signal wants a captcha solved before this account sends more "
                "messages, and only this server's operator can solve it. Ask "
                "them to: the server's log names the account and the challenge."
            )
            logger.error(
                "Signal wants a captcha for account %s. Solve one at "
                "https://signalcaptchas.org/challenge/generate.html, then call "
                "submitRateLimitChallenge on the Signal daemon's /api/v1/rpc with "
                'params {"account": "%s", "challenge": "%s", "captcha": "<the '
                'signalcaptcha:// link>"}',
                self._aci,
                self._aci,
                token,
            )
            return
        self._attentions["captcha"] = (
            "Signal wants a captcha solved before this account sends more "
            "messages. Open https://signalcaptchas.org/challenge/generate.html, "
            "solve it and copy the signalcaptcha:// link. Then send it to your "
            "signal-cli daemon: a JSON-RPC call to its /api/v1/rpc with method "
            f'submitRateLimitChallenge and params account "{self._number or self._aci}", '
            f'challenge "{token}" and captcha set to the link.'
        )
        logger.error("Signal wants a captcha for account %s", self._aci)

    async def _note_partial(
        self, channel_id: str, failed: list[RecipientResult]
    ) -> None:
        """Say once, in the group, that a message missed some of its members.
        Never who: their numbers are theirs."""
        key = (channel_id, frozenset(r.aci or "?" for r in failed))
        now = time.monotonic()
        if now - self._partial_told.get(key, -86_400.0) < 86_400.0:
            return
        self._partial_told[key] = now
        count = len(failed)
        try:
            await self._send_once(
                channel_id,
                "send",
                {
                    "message": (
                        f"⚠️ That message didn't reach {count} "
                        f"{'person' if count == 1 else 'people'} in this group: "
                        "Signal couldn't deliver it to them."
                    )
                },
                "a notice",
            )
        except (
            SignalRefused,
            SignalThrottled,
            SignalDaemonError,
            httpx.HTTPError,
        ) as exc:
            logger.warning(
                "Could not tell Signal group %s a message missed %d members: %s",
                channel_id,
                count,
                exc,
            )

    def _message_params(
        self, body: str, thread_root_id: str | None
    ) -> dict[str, object]:
        marked, acis = mark_mentions(body, self._people)
        text, styles = to_signal_text(marked)
        params: dict[str, object] = {"message": text}
        if styles:
            params["textStyle"] = styles
        mentions = place_mentions(text, acis)
        if mentions:
            params["mention"] = mentions
        params.update(_quote(thread_root_id))
        return params

    async def _send_text(
        self,
        channel_id: str,
        body: str,
        thread_root_id: str | None,
        *,
        attachments: list[str] | None = None,
    ) -> str:
        """Send Markdown `body` in as many messages as it takes, returning the
        first's ref. Once the first is out, a later part that fails leaves
        what went out and raises `MessagePartlySent`."""
        chunks = split_message(body, MAX_MESSAGE) or [""]
        params = self._message_params(chunks[0], thread_root_id)
        if attachments:
            params["attachment"] = attachments
        first = self._ref(
            await self._send_once(channel_id, "send", params, "a message")
        )
        further: list[str] = []
        for index, chunk in enumerate(chunks[1:], start=1):
            try:
                ts = await self._send_once(
                    channel_id, "send", self._message_params(chunk, None), "a message"
                )
            except (
                SignalRefused,
                SignalThrottled,
                SignalDaemonError,
                BridgeOperationError,
                ValueError,
                httpx.TransportError,
            ) as exc:
                logger.error(
                    "Failed to send part %d of %d to Signal chat %s: %s",
                    index + 1,
                    len(chunks),
                    channel_id,
                    exc,
                )
                raise MessagePartlySent(
                    platform="Signal",
                    first_ref=first,
                    delivered=index,
                    total=len(chunks),
                ) from exc
            further.append(self._ref(ts))
        if further:
            self._further_refs[first] = further
            while len(self._further_refs) > _REFS_KEPT:
                self._further_refs.popitem(last=False)
        return first

    def take_further_refs(self, message_ref: str) -> list[str]:
        return self._further_refs.pop(message_ref, [])

    async def _reply_quietly(
        self, channel_id: str, markdown: str, quoting: str | None
    ) -> None:
        """Send `markdown` as Switch; a failure is logged, not raised: this
        answers something a person did, which has been dealt with either
        way."""
        try:
            await self._send_text(channel_id, markdown, quoting)
        except (
            SignalRefused,
            SignalThrottled,
            SignalDaemonError,
            MessagePartlySent,
            BridgeOperationError,
            httpx.HTTPError,
        ) as exc:
            logger.warning("Could not reply in Signal chat %s: %s", channel_id, exc)

    async def send_message(
        self,
        channel_id: str,
        sender_name: str,
        content: str,
        thread_root_id: str | None = None,
        *,
        room_wide_mention: bool = False,
    ) -> str | None:
        """One account posts for every agent, so the agent's name heads the
        body. A reply under a thread quotes the thread's root."""
        agent = await self.agent_rendering(sender_name)
        return await self._send_text(
            channel_id,
            _attribute(sender_name, agent.body_label, content),
            thread_root_id,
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
        return await self._send_text(
            channel_id,
            self._admin_body(self.translate_outbound(content), drawn),
            thread_root_id,
        )

    async def notify_privately(
        self,
        *,
        channel_id: str,
        channel_name: str | None,
        user_id: str,
        content: str,
        thread_root_id: str | None,
    ) -> None:
        """A message in the person's direct chat with the account, quoting
        theirs when it was there."""
        where = (
            f"About your message in {channel_name}: "
            if _group_id(channel_id) is not None and channel_name
            else ""
        )
        try:
            await self._send_text(
                user_id,
                where + self.translate_outbound(content),
                thread_root_id if channel_id == user_id else None,
            )
        except SignalRefused as refused:
            raise PrivateNoticeRefused(refused.reason) from refused
        except MessagePartlySent as partial:
            logger.error(
                "A notice to Signal chat %s was sent in part: %s", user_id, partial
            )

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
        return await self.send_attachments(
            channel_id,
            sender_name,
            [OutboundAttachment(filename=filename, mimetype=mimetype, data=data)],
            caption,
            thread_root_id,
        )

    async def send_attachments(
        self,
        channel_id: str,
        sender_name: str,
        files: list[OutboundAttachment],
        caption: str | None = None,
        thread_root_id: str | None = None,
    ) -> str | None:
        """Every file in one message, as data addresses this adapter builds,
        so signal-cli reads nothing from its own disk. A file over Signal's
        limit is named in the caption instead."""
        sendable = [f for f in files if len(f.data) <= MAX_ATTACHMENT_BYTES]
        notes = [
            "_sent an attachment that couldn't be relayed:_ "
            f"{self.escape_label_for_body(f.filename)} (over Signal's 100 MB limit)"
            for f in files
            if len(f.data) > MAX_ATTACHMENT_BYTES
        ]
        agent = await self.agent_rendering(sender_name)
        text = "\n".join(
            part
            for part in (self.translate_outbound(caption) if caption else "", *notes)
            if part
        )
        body = _attribute(sender_name, agent.body_label, text)
        return await self._send_text(
            channel_id,
            body,
            thread_root_id,
            attachments=[_data_uri(f) for f in sendable],
        )

    async def update_message(
        self, channel_id: str, message_ref: str, new_content: str
    ) -> None:
        raise NotImplementedError(
            f"Signal messages are not edited here ({message_ref} in {channel_id}): "
            "edits_messages is False"
        )

    async def delete_message(self, channel_id: str, message_ref: str) -> None:
        raise NotImplementedError(
            f"Signal messages are not deleted here ({message_ref} in {channel_id}): "
            "edits_messages is False"
        )

    async def update_rich(
        self,
        channel_id: str,
        agent_name: str,
        message_ref: str,
        content: RichContent,
        thread_root_id: str | None,
    ) -> None:
        raise NotImplementedError(
            f"Signal cannot redraw message {message_ref} in {channel_id}: "
            "edits_messages is False"
        )

    # ── Working indicators ───────────────────────────────────────────────────

    async def send_typing(
        self, channel_id: str, sender_name: str, is_typing: bool
    ) -> None:
        await self._send_typing(channel_id, stop=not is_typing)

    async def _send_typing(self, channel_id: str, *, stop: bool) -> None:
        try:
            await self._call("sendTyping", {**self._target(channel_id), "stop": stop})
        except (
            SignalRefused,
            SignalDaemonError,
            BridgeOperationError,
            httpx.HTTPError,
        ) as exc:
            logger.debug("Could not send typing to Signal chat %s: %s", channel_id, exc)

    async def notify_working(
        self, channel_id: str, agent_name: str, thread_root_id: str | None
    ) -> None:
        """Typing, once. It is kept up only while a message carries the
        working mark (`mark_activity`), since only taking that mark off says
        the turn is over."""
        await self._send_typing(channel_id, stop=False)

    def _keep_typing(self, channel_id: str) -> None:
        typing = self._typing.setdefault(channel_id, _Typing())
        if typing.task is None or typing.task.done():
            typing.task = asyncio.create_task(self._typing_loop(channel_id))

    async def _typing_loop(self, channel_id: str) -> None:
        """Signal's typing indicator lasts about 15 seconds, so it is sent
        again while a message in the chat carries the working mark, and given
        up on after a while."""
        started = time.monotonic()
        while time.monotonic() - started < self.typing_gives_up_seconds:
            typing = self._typing.get(channel_id)
            if typing is None or not typing.refs:
                break
            await self._send_typing(channel_id, stop=False)
            await asyncio.sleep(self.typing_every_seconds)
        self._typing.pop(channel_id, None)

    async def _drop_typing_ref(self, channel_id: str, message_ref: str) -> None:
        typing = self._typing.get(channel_id)
        if typing is not None:
            typing.refs.discard(message_ref)
            if not typing.refs:
                await self._stop_typing(channel_id)

    async def _stop_typing(self, channel_id: str) -> None:
        typing = self._typing.pop(channel_id, None)
        if typing is not None and typing.task is not None:
            typing.task.cancel()
        await self._send_typing(channel_id, stop=True)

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
        """👀 on the message being worked on, with a read receipt and the
        typing indicator; taken off after, and the indicator stopped once no
        turn in the chat is open."""
        parsed = _parse_ref(message_ref)
        if parsed is None:
            raise ActivityMarkRefused(
                f"Cannot mark {message_ref}: it is not a Signal message ref"
            )
        timestamp, author = parsed
        if mark != "working":
            return
        if on:
            self._typing.setdefault(channel_id, _Typing()).refs.add(message_ref)
            self._keep_typing(channel_id)
        else:
            await self._drop_typing_ref(channel_id, message_ref)
        try:
            await self._call(
                "sendReaction",
                {
                    **self._target(channel_id),
                    "emoji": _WORKING_REACTION,
                    "targetAuthor": author,
                    "targetTimestamp": timestamp,
                    "remove": not on,
                },
            )
        except (SignalDaemonError, SignalRefused) as exc:
            refusal = (
                refusal_of(
                    exc, group=_group_id(channel_id) is not None, what="a reaction"
                )
                if isinstance(exc, SignalDaemonError)
                else exc
            )
            if not isinstance(refusal, SignalRefused):
                if refusal is exc:
                    raise
                raise refusal from exc
            if on:
                await self._drop_typing_ref(channel_id, message_ref)
            raise ActivityMarkRefused(
                f"signal-cli would not {'add' if on else 'remove'} the working "
                f"reaction on {message_ref}: {redact_numbers(str(exc))}"
            ) from exc
        if on:
            await self._send_receipt(author, timestamp, "read")

    async def _send_receipt(
        self, author: str, timestamp: int, kind: _ReceiptKind
    ) -> None:
        try:
            await self._call(
                "sendReceipt",
                {"recipient": author, "targetTimestamp": [timestamp], "type": kind},
            )
        except (SignalDaemonError, BridgeOperationError, httpx.HTTPError) as exc:
            logger.debug("Could not send a Signal read receipt: %s", exc)

    # ── Cards ────────────────────────────────────────────────────────────────

    def rich_fallback_limit(self) -> int:
        return MAX_MESSAGE

    async def post_rich(
        self,
        channel_id: str,
        agent_name: str,
        content: RichContent,
        thread_root_id: str | None = None,
    ) -> str:
        """A request card as text, and for a single choice Signal can show as
        a poll, the poll under it: the poll is the card's post, so a vote
        answers it. Typing the option's number answers it either way."""
        if isinstance(content, TurnActivity) and not content.status_only:
            raise ValueError(
                f"Signal draws no message for turn {content.turn.turn_id}: it "
                "cannot edit one as the turn moves (edits_messages is False)"
            )
        agent = await self.agent_rendering(agent_name)
        if isinstance(content, RequestCard):
            poll = self._poll_for(content, channel_id)
            if poll is not None:
                question, options = poll
                drawn = render_request(
                    content.request,
                    content.reference,
                    escape=self._rich_escape,
                    limit=MAX_MESSAGE - 200,
                    markup=self.rich_markup(),
                    responder=None,
                    unavailable_reason=content.unavailable_reason,
                    control_label_limit=None,
                    tick_menu=False,
                )
                if drawn.answerable:
                    text_ref = await self._post_rich_text(
                        channel_id,
                        _attribute(agent_name, agent.body_label, drawn.text),
                        thread_root_id,
                        fallback=self.rich_fallback_text(content),
                    )
                    try:
                        return await self._send_poll(
                            channel_id, question, options, content.reference.token
                        )
                    except (
                        SignalRefused,
                        SignalThrottled,
                        SignalDaemonError,
                        BridgeOperationError,
                        httpx.TransportError,
                    ) as exc:
                        logger.error(
                            "The poll for card %s didn't reach Signal chat %s, so "
                            "it is answered by typing: %s",
                            content.reference.handle,
                            channel_id,
                            exc,
                        )
                        return text_ref
        text = self.rich_fallback_text(content)
        return await self._post_rich_text(
            channel_id,
            _attribute(agent_name, agent.body_label, text),
            thread_root_id,
            fallback=text,
        )

    def _poll_for(
        self, card: RequestCard, channel_id: str
    ) -> tuple[str, list[str]] | None:
        """The poll a card is drawn as, or None for numbered text only: no
        interaction handler, a form one choice cannot answer, too few or too
        many options, or a direct chat while polls there are off."""
        if self._on_interaction is None:
            return None
        if _group_id(channel_id) is None and not self.POLLS_IN_DIRECT_CHATS:
            return None
        controls: list[Control] = offered_controls(card.request)
        if len(controls) not in POLL_OPTIONS:
            return None
        content = card.request.content
        if isinstance(content, ApprovalContent):
            question = content.title
        else:
            asked = content.questions[0]
            question = asked.prompt or asked.title or content.title
        options = [
            fit_utf16(numbered_label(c, POLL_OPTION_LIMIT), POLL_OPTION_LIMIT)
            for c in controls
        ]
        return fit_utf16(question.strip() or "Choose one", POLL_QUESTION_LIMIT), options

    async def _send_poll(
        self, channel_id: str, question: str, options: list[str], token: str
    ) -> str:
        if utf16_len(question) > POLL_QUESTION_LIMIT or any(
            utf16_len(o) > POLL_OPTION_LIMIT for o in options
        ):
            raise ValueError("A Signal poll's question or option is over its limit")
        ts = await self._send_once(
            channel_id,
            "sendPollCreate",
            {"question": question, "option": options, "noMulti": True},
            "a poll",
        )
        ref = self._ref(ts)
        self._remember_poll(ref, _Poll(token=token, channel_id=channel_id))
        if not self._listening:
            self._hand_to_holder(
                {
                    "kind": "signal_poll",
                    "ref": ref,
                    "token": token,
                    "channel": channel_id,
                }
            )
        return ref

    def _remember_poll(self, ref: str, poll: _Poll) -> None:
        self._polls[ref] = poll
        while len(self._polls) > _REFS_KEPT:
            self._polls.popitem(last=False)

    async def receive_relayed(self, request: Mapping[str, str]) -> None:
        """A poll a quiet copy sent, so a vote on it here finds its token."""
        if request.get("kind") != "signal_poll":
            await super().receive_relayed(request)
            return
        self._remember_poll(
            request["ref"], _Poll(token=request["token"], channel_id=request["channel"])
        )

    async def _post_rich_text(
        self,
        channel_id: str,
        body: str,
        thread_root_id: str | None,
        *,
        fallback: str,
    ) -> str:
        """Post a card's text. What surely sent nothing is raised as
        `RichContentFailed` (or `RichContentThrottled`), so the card is posted
        again; only a send that may have gone out is raised as itself: an
        answer lost on the way, or one signal-cli gave that Switch couldn't
        read (compressed, too large, not JSON, or naming no timestamp)."""
        try:
            return await self._send_text(channel_id, body, thread_root_id)
        except MessagePartlySent as partial:
            logger.error(
                "A card in Signal chat %s was sent in part: %s", channel_id, partial
            )
            return partial.first_ref
        except SignalRefused as refused:
            raise RichContentFailed(
                f"Signal refused the message in chat {channel_id}: {refused}",
                text=fallback,
            ) from refused
        except SignalThrottled as busy:
            raise RichContentThrottled(
                retry_after=busy.retry_after, text=fallback
            ) from busy
        except (SignalAnswerLost, SignalAnswerUnreadable):
            raise
        except (SignalDaemonError, SignalAccountUnavailable, ValueError) as error:
            raise RichContentFailed(
                f"signal-cli didn't send the card in chat {channel_id}: "
                f"{redact_numbers(str(error))}",
                text=fallback,
            ) from error

    async def post_request_outcome(
        self,
        channel_id: str,
        agent_name: str,
        card: RequestCard,
        card_ref: str,
        thread_root_id: str | None,
    ) -> str:
        """The outcome under the card, then its poll closed, so nobody votes
        on a settled question."""
        ref = await super().post_request_outcome(
            channel_id, agent_name, card, card_ref, thread_root_id
        )
        await self._close_poll(channel_id, card_ref)
        return ref

    async def _close_poll(self, channel_id: str, poll_ref: str) -> None:
        if self._polls.pop(poll_ref, None) is None:
            return
        parsed = _parse_ref(poll_ref)
        if parsed is None:
            return
        try:
            await self._send_once(
                channel_id,
                "sendPollTerminate",
                {"pollTimestamp": parsed[0]},
                "a poll's end",
            )
        except (
            SignalRefused,
            SignalThrottled,
            SignalDaemonError,
            BridgeOperationError,
            httpx.HTTPError,
        ) as exc:
            logger.warning("Could not close Signal poll %s: %s", poll_ref, exc)

    def is_direct_chat(self, channel_id: str) -> bool:
        return _group_id(channel_id) is None

    def responder_label(self, channel_id: str, external_user_id: str) -> str | None:
        return "you" if external_user_id == channel_id else None

    async def tell_actor(
        self,
        channel_id: str,
        actor_ref: str,
        actor_name: str,
        thread_ref: str | None,
        text: str,
    ) -> None:
        """Quoting the card they answered. A direct chat is theirs alone; in
        a group the notice names whose answer it was."""
        notice = self.escape_label_for_body(text)
        if _group_id(channel_id) is not None:
            notice = f"{self.escape_label_for_body(actor_name)}: {notice}"
        try:
            await self._reply_quietly(channel_id, notice, thread_ref)
        except Exception:
            logger.warning(
                "Could not tell %s in Signal chat %s that their answer did not "
                "land. The notice was: %s",
                actor_ref,
                channel_id,
                text,
                exc_info=True,
            )

    # ── Direct prompts ───────────────────────────────────────────────────────

    def direct_prompt_unavailable(self) -> str | None:
        return None

    async def send_direct_prompt(
        self, external_user_id: str, prompt: DirectPrompt
    ) -> str:
        """The prompt's text, then a poll of its numbers in the person's direct
        chat; the poll is what a vote names."""
        options = [
            fit_utf16(f"{i}. {label}", POLL_OPTION_LIMIT)
            for i, label in enumerate(prompt.labels, start=1)
        ]
        if len(options) not in POLL_OPTIONS:
            raise DirectMessageUnavailable(
                "That prompt doesn't fit a Signal poll. Use the code instead."
            )
        try:
            await self._send_text(
                external_user_id, self.translate_outbound(prompt.text), None
            )
        except (SignalRefused, SignalThrottled, SignalDaemonError) as exc:
            raise DirectMessageUnavailable(
                f"Switch couldn't message that Signal account{_why_unsent(exc)}. "
                "Use the code instead."
            ) from exc
        except MessagePartlySent as partial:
            raise DirectMessageUnavailable(
                "Only part of Switch's message reached that Signal account, and "
                "not the numbers to pick from. Use the code instead."
            ) from partial
        try:
            return await self._send_poll(
                external_user_id,
                fit_utf16("Choose your number", POLL_QUESTION_LIMIT),
                options,
                prompt.token,
            )
        except (SignalRefused, SignalThrottled, SignalDaemonError) as exc:
            raise DirectMessageUnavailable(
                "Switch's message reached that Signal account, but the numbers "
                "to pick from didn't. Use the code instead."
            ) from exc

    def direct_prompt_link(self, message_ref: str) -> str | None:
        return self._chat_link()

    async def settle_direct_prompt(self, message_ref: str, text: str) -> None:
        poll = self._polls.get(message_ref)
        if poll is None:
            logger.warning(
                "Cannot reply to Signal prompt %s: it isn't known here. It was "
                "answered: %s",
                message_ref,
                text,
            )
            return
        await self._reply_quietly(
            poll.channel_id, self.translate_outbound(text), message_ref
        )
        await self._close_poll(poll.channel_id, message_ref)

    # ── Channels and identity ────────────────────────────────────────────────

    async def create_channel(
        self,
        name: str,
        topic: str,
        *,
        channel_type: ChannelType = "channel_public",
        owner_external_id: str | None = None,
    ) -> CreatedChannel:
        raise ChannelCreationUnsupported(
            "Switch can't create a Signal group: a linked member adds Switch's "
            "number to one, and its room is made then."
        )

    async def get_channel_type(self, channel_id: str) -> ChannelType:
        return "channel_private" if _group_id(channel_id) is not None else "lobby"

    async def list_channel_members(
        self, channel_id: str, *, known_people: Collection[str] = ()
    ) -> ChannelMembers | None:
        """A group's members as signal-cli has them now. None for a direct
        chat, which is its one person, and for a group the account is not
        in. Someone Switch hasn't heard from yet is listed under their tag,
        as their join would be."""
        group_id = _group_id(channel_id)
        if group_id is None or self._session is None:
            return None
        info = await self._group_info(group_id)
        if info is None or not info.member:
            return None
        known = set(known_people)
        return ChannelMembers(
            members={
                aci: "" if aci in known else self._handles.get(aci) or _tag(aci)
                for aci in sorted(info.members)
            },
            complete=True,
        )

    def can_list_channel_members(
        self, channel_id: str, channel_type: str | None
    ) -> bool:
        return _group_id(channel_id) is not None

    async def home_deeplink(self) -> str | None:
        return self._chat_link()

    def _chat_link(self) -> str | None:
        if self._number is None:
            return None
        return f"https://signal.me/#p/{self._number}"

    async def require_bindable_channel(self, channel_id: str) -> None:
        """A direct chat gets its room when its person writes, once they are
        linked; bound by hand, a stranger would be handed another room's
        agents. A group must be one the account is in."""
        group_id = _group_id(channel_id)
        if group_id is None:
            raise ChannelNotBindable(
                "A Signal direct chat gets its room when the person writes to "
                "Switch's number, once their Signal account is linked. It can't "
                "be linked to a room by its id."
            )
        info = await self._group_info(group_id)
        if info is None or not info.member:
            raise ChannelNotBindable(
                "Switch's Signal account isn't in that group. A linked member "
                "adds it to the group, and the room is made then."
            )

    async def add_agents_to_channel(
        self, channel_id: str, agent_names: list[str]
    ) -> None:
        """Nothing: every agent speaks as the one account."""

    async def add_users_to_channel(
        self,
        channel_id: str,
        user_names: list[str],
        user_external_ids: list[str],
    ) -> list[str]:
        """Switch adds nobody to a Signal chat; people are added on the phone."""
        return list(user_external_ids)

    async def create_agent_identity(self, agent: AgentIdentity) -> None:
        """Nothing: agents have no identity of their own on Signal."""

    async def remove_agent_identity(self, agent: AgentIdentity) -> None:
        """Nothing: agents have no identity of their own on Signal."""

    async def get_channel_agent_names(self, channel_id: str) -> list[str]:
        return []

    # ── Files ────────────────────────────────────────────────────────────────

    async def download_inbound_file(self, file: PendingFile) -> Attachment:
        if not _ATTACHMENT_ID.fullmatch(file.source):
            raise ValueError(f"{file.source!r} is not a signal-cli attachment id")
        cap = self._max_attachment_bytes
        if file.size is not None and file.size > cap:
            raise too_large(file.size, cap)
        try:
            result = await self._call(
                "getAttachment",
                {"id": file.source},
                answer_limit=-(-cap // 3) * 4 + _ATTACHMENT_ANSWER_OVERHEAD,
            )
        except SignalAnswerTooLarge as exc:
            raise over_limit(cap) from exc
        encoded = result.get("data") if isinstance(result, Mapping) else None
        if not isinstance(encoded, str) or not encoded:
            raise BridgeOperationError("signal-cli returned no data for the attachment")
        decoded_size = len(encoded) // 4 * 3 - (len(encoded) - len(encoded.rstrip("=")))
        if decoded_size > cap:
            raise too_large(decoded_size, cap)
        try:
            data = base64.b64decode(encoded, validate=True)
        except binascii.Error as exc:
            raise BridgeOperationError(
                "signal-cli returned an attachment that isn't base64"
            ) from exc
        if len(data) > cap:
            raise too_large(len(data), cap)
        return Attachment(filename=file.filename, mimetype=file.mimetype, data=data)

    # ── Markup ───────────────────────────────────────────────────────────────

    def _render_outbound(self, content: str) -> str:
        """Kept as Markdown: a send turns it into Signal's text styles."""
        return content

    def translate_inbound(self, raw_message: str) -> str:
        return raw_message


def _refusal_in(exc: BaseException, test: Callable[[SignalRefused], bool]) -> bool:
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, SignalRefused):
            return test(seen)
        seen = seen.__cause__
    return False


def _group_id(channel_id: str) -> str | None:
    if channel_id.startswith(GROUP_PREFIX):
        return channel_id.removeprefix(GROUP_PREFIX)
    return None


def _number_named(connection_config: Mapping[str, object]) -> str:
    """Where people write to reach Switch: the connection's own number, which
    is the team's. An account made without a phone number, or one entered by
    its ACI, has none to give, and signal-cli says nothing of its username,
    so it is named without one."""
    number = connection_config.get("number")
    if connection_config.get("event_delivery") != "shared":
        account = connection_config.get("account")
        number = (
            account if isinstance(account, str) and E164.fullmatch(account) else None
        )
    if isinstance(number, str) and E164.fullmatch(number):
        return f"this connection's Signal number, {number}"
    return "your team's Signal account for Switch"


#: What keeps the stream from working (`_stream_trouble`), as the connection
#: says it.
_STREAM_NOTES = {
    "unauthorized": (
        "Your signal-cli daemon refused Switch's secret, so messages sent to "
        "this Signal account aren't reaching Switch. Edit this connection to "
        "give it the daemon's current secret. Switch keeps trying."
    ),
    "host_refused": (
        "Your signal-cli daemon answers only requests addressed to localhost, "
        "so messages sent to this Signal account aren't reaching Switch. Put "
        "it behind a proxy that sets the Host header to localhost, or have it "
        "listen on 0.0.0.0. Switch keeps trying."
    ),
    "unreachable": (
        "Switch can't reach your signal-cli daemon, so messages sent to this "
        "Signal account aren't reaching Switch. Check that the daemon is "
        "running and that Switch can reach its address. Switch keeps trying."
    ),
    "silent": (
        "Your signal-cli daemon's event stream sends nothing, not even "
        "keepalives, so messages sent to this Signal account aren't reaching "
        "Switch. A proxy in front of the daemon may be buffering it: turn "
        "buffering off for /api/v1/events. Switch keeps trying."
    ),
    "stopped": (
        "Switch stopped reading this Signal account after an unexpected "
        "error, so messages sent to it aren't reaching Switch. Restart this "
        "connection; the server's log has the error."
    ),
}


async def _next_event(events: AsyncIterator[SignalEvent]) -> SignalEvent | None:
    """The stream's next event; None once it has ended."""
    try:
        return await anext(events)
    except StopAsyncIteration:
        return None


_LINK_AGAIN_OFFICIAL = (
    "Signal no longer has this account linked to Switch: it was unlinked from "
    "the phone (Signal → Settings → Linked devices), or the server lost its "
    "copy. Link it again from its phone. Messages sent to it meanwhile don't "
    "reach Switch."
)

#: A connection on the official app whose install no longer holds its
#: account (`_until_installed`), as the connection says it.
_NOT_INSTALLED = (
    "Signal was disconnected from this connection, so Switch no longer reads "
    "its account. Delete this connection under Messaging apps."
)


def _attribute(sender_name: str, label: str, content: str) -> str:
    """The agent's mark and name at the head of the body: one account posts
    for every agent. A star in the name would end the bold early, so it is
    drawn as the asterisk operator."""
    name = f"{agent_marker(sender_name)} **{label.replace('*', _ASTERISK_OPERATOR)}**"
    if not content:
        return name
    return f"{name}\n{content}" if "\n" in content else f"{name}: {content}"


def _profile_name(raw: object) -> str | None:
    """A person's Signal name without any phone number in it, which is never
    shown, or None where nothing else is left."""
    if not isinstance(raw, str):
        return None
    name = " ".join(_DIGIT_RUN.sub(_unless_a_number, raw).split())
    if not name or _PHONE_LIKE.fullmatch(name):
        return None
    return name


def _unless_a_number(run: re.Match[str]) -> str:
    digits = sum(character.isdigit() for character in run.group())
    return " " if digits >= _PHONE_DIGITS else run.group()


def _contacts_of(raw: object) -> dict[str, _Contact]:
    """The account's contacts by ACI, from signal-cli's `listContacts`."""
    if not isinstance(raw, list):
        return {}
    contacts: dict[str, _Contact] = {}
    for item in raw:
        if not isinstance(item, Mapping) or not item.get("uuid"):
            continue
        profile = item.get("profile")
        contacts[str(item["uuid"]).lower()] = _Contact(
            on_phone=any(_named(item.get(key)) for key in _PHONE_NAME_FIELDS),
            profile_name=(
                " ".join(
                    str(profile[key]).strip()
                    for key in ("givenName", "familyName")
                    if _named(profile.get(key))
                )
                or None
            )
            if isinstance(profile, Mapping)
            else None,
        )
    return contacts


def _named(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _tag(aci: str) -> str:
    return f"signal_{aci.replace('-', '')[:8].lower()}"


def _handle(name: str | None, aci: str) -> str:
    """The handle a person is filed under: their name joined up, then the
    first characters of their ACI, which keeps two people of one name apart
    and a name from being an agent's."""
    stem = re.sub(r"\W", "", name or "")
    tag = aci.replace("-", "")[:8].lower()
    return f"{stem}_{tag}" if stem else f"signal_{tag}"


def _parse_ref(ref: str) -> tuple[int, str] | None:
    timestamp, _, author = ref.partition(":")
    if not timestamp.isdigit() or not ACI.fullmatch(author):
        return None
    return int(timestamp), author.lower()


def _quote(thread_root_id: str | None) -> dict[str, object]:
    parsed = _parse_ref(thread_root_id) if thread_root_id else None
    if parsed is None:
        return {}
    return {"quoteTimestamp": parsed[0], "quoteAuthor": parsed[1]}


def _quote_ref(quote: object) -> str | None:
    if not isinstance(quote, Mapping):
        return None
    timestamp = quote.get("id")
    author = quote.get("authorUuid")
    if not isinstance(timestamp, int) or not isinstance(author, str) or not author:
        return None
    return f"{timestamp}:{author.lower()}"


def _parse_command(text: str) -> tuple[str, str] | None:
    command = _COMMAND.match(text)
    if command is None:
        return None
    return command.group(1), (command.group(2) or "").strip()


def _sent_at(timestamp: int) -> datetime:
    return datetime.fromtimestamp(timestamp / 1000, UTC)


def _expires(data: Mapping[str, object]) -> bool:
    seconds = data.get("expiresInSeconds")
    return isinstance(seconds, int) and seconds > 0


def _has_content(data: Mapping[str, object]) -> bool:
    return bool(
        data.get("message")
        or data.get("attachments")
        or data.get("sticker")
        or data.get("pollCreate")
    )


def _pending_files(
    data: Mapping[str, object],
) -> tuple[list[PendingFile], list[AttachmentFailure]]:
    pending: list[PendingFile] = []
    failures: list[AttachmentFailure] = []
    for item in data.get("attachments") or []:  # type: ignore[attr-defined]
        if not isinstance(item, Mapping):
            continue
        mimetype = _safe_mimetype(item.get("contentType"))
        if mimetype == _LONG_TEXT:
            continue
        attachment_id = item.get("id")
        filename = _safe_filename(item.get("filename"), attachment_id, mimetype)
        if not isinstance(attachment_id, str) or not _ATTACHMENT_ID.fullmatch(
            attachment_id
        ):
            failures.append(
                AttachmentFailure(
                    filename=filename,
                    reason="Signal gave it no id Switch could fetch it by",
                )
            )
            continue
        size = item.get("size")
        pending.append(
            PendingFile(
                filename=filename,
                mimetype=mimetype,
                size=size if isinstance(size, int) else None,
                source=attachment_id,
            )
        )
    return pending, failures


def _safe_mimetype(raw: object) -> str:
    if isinstance(raw, str):
        bare = raw.split(";", 1)[0].strip().lower()
        if _MIMETYPE.fullmatch(bare):
            return bare
    return "application/octet-stream"


def _safe_filename(raw: object, attachment_id: object, mimetype: str) -> str:
    """A filename with nothing in it that could name a path, break a data
    address, or hide in a log line."""
    name = ""
    if isinstance(raw, str):
        name = re.split(r"[/\\]", raw)[-1]
        name = _UNSAFE_FILENAME.sub("_", name).strip(" .")[:120]
    if name:
        return name
    stem = (
        _UNSAFE_FILENAME.sub("_", attachment_id.split(".", 1)[0])[:16]
        if isinstance(attachment_id, str)
        else "file"
    )
    extension = mimetypes.guess_extension(mimetype) or ""
    return f"{mimetype.split('/', 1)[0]}_{stem}{extension}"


def _uuids(raw: object) -> set[str]:
    """The ACIs of a list of signal-cli people (members, contacts)."""
    if not isinstance(raw, list):
        return set()
    return {
        str(item["uuid"]).lower()
        for item in raw
        if isinstance(item, Mapping) and item.get("uuid")
    }


def _why_unsent(exc: Exception) -> str:
    """What to add to "Switch couldn't message that Signal account" for a
    person to read; empty when there is nothing useful to say."""
    if isinstance(exc, SignalRefused):
        return f": {exc.reason.rstrip('.')}"
    if isinstance(exc, SignalThrottled):
        if exc.captcha_token:
            return ": Signal wants a captcha solved before it sends more"
        return " right now"
    return ""


def _data_uri(file: OutboundAttachment) -> str:
    """The file as a data address. signal-cli URL-decodes each parameter
    (`DataURI.of`), so the name is percent-encoded: a bare `%` would fail the
    whole send, a `+` arrive as a space, an `=` lose the name."""
    mimetype = _safe_mimetype(file.mimetype)
    filename = quote(_safe_filename(file.filename, None, mimetype), safe="")
    encoded = base64.b64encode(file.data).decode("ascii")
    return f"data:{mimetype};filename={filename};base64,{encoded}"
