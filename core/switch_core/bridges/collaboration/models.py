from dataclasses import dataclass
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, SecretStr

from switch_core.sessions.attachments import normalise_mime_type

MimeType = Annotated[str, AfterValidator(normalise_mime_type)]
"""A media type with its parameters stripped.

Platforms report the type of a text file with a charset attached — Mattermost
and Discord both return ``text/plain; charset=utf-8`` — and every consumer of
an attachment compares against bare types, so the parameter comes off here,
once, rather than in each adapter.
"""

ChannelType = Literal["lobby", "channel_public", "channel_private", "group", "direct"]

ChannelRetirement = Literal["archived", "deleted", "left", "kept"]
"""What deleting a room does to its platform channel when all goes to plan.

`left` is the bot leaving a chat it cannot archive or delete; `kept` is a
channel Switch has no permission to touch, which somebody removes on the
platform itself.
"""

PrivateNoticeDelivery = Literal["ephemeral", "direct_message", "in_channel"]
"""How a bridge says something to one person about a message they posted.

`ephemeral` is shown in the channel to that person alone; `direct_message`
goes to a private chat between them and the bot; `in_channel` is a platform
where a bot can do neither unprompted, so the notice is posted where everyone
in the channel sees it.
"""


class RetireOutcome(BaseModel):
    """What happened to a room's platform channel when the room was deleted.

    `failed` means the channel is still there and needs cleaning up by hand;
    `reason` says why, in the platform's or the bridge's words.
    """

    outcome: Literal["archived", "deleted", "left", "kept", "failed"]
    reason: str | None = None

    @classmethod
    def failed(cls, reason: str) -> Self:
        return cls(outcome="failed", reason=reason)


class CreatedChannel(BaseModel):
    """A channel a bridge provisioned for a room.

    `name` is the name the platform shows for it, in the form the bridge
    reports when the channel is renamed. It can differ from what was asked
    for: the platform's naming rules applied, and a suffix where the name was
    taken.

    `setup_note` is what someone has to do on the platform before Switch can
    post in the channel, in words for the person who made the room, or None
    when the channel is ready. Most platforms never need one; a Teams private
    channel does, because the app has to be added to it by hand.
    """

    id: str
    name: str
    setup_note: str | None = None


class ChannelCreationUnsupported(ValueError):
    """Raised when a bridge will not create a channel for a new room.

    The platform has no such call — a Telegram bot cannot create a chat — an
    operator has withheld it from this connection, or the connection lacks
    what a channel needs, such as a Teams default team. All are answers to a
    caller's request rather than faults, so this is a ``ValueError``: every
    door into room creation already turns one into a 4xx carrying the message,
    where an unexpected exception becomes an opaque 500 and the explanation
    never leaves the server.
    """


class ChannelNotUsable(ValueError):
    """A room was asked to use an existing channel the platform says it cannot.

    Not found, or the Switch app is not in it. The message carries the
    platform's own reason, since that is what tells the person what to fix.
    """


class ChannelInUse(ValueError):
    """A room was asked to use a channel another room already uses.

    A channel maps to at most one room. A `ValueError` so that paths without
    a status of their own still answer it as the caller's mistake; the gateway
    answers it with a 409.
    """

    def __init__(self, external_channel_id: str) -> None:
        super().__init__(
            f"Channel {external_channel_id} is already used by a room. A "
            "channel can belong to only one room: choose another channel, or "
            "move that room off it first."
        )
        self.external_channel_id = external_channel_id


class PrivateChannelBindRefused(PermissionError):
    """A room was asked to bind to an existing private channel by someone who
    may not: neither a workspace admin nor, through an account they linked,
    a member of the channel. Binding it would give them every message posted
    there."""


class PrivateChannelOwnerMissing(ValueError):
    """A private channel was asked for on a platform that needs a person to own
    it, and the person asking has no linked account there to name."""


class WebhookDeliveryUnsupported(RuntimeError):
    """A verified inbound event was routed to a bridge that cannot take one.

    Only reachable when a bridge is recorded as serving an installed workspace
    and its adapter receives events some other way — so it is a deployment
    inconsistency rather than anything the sender did, and it is raised rather
    than logged-and-dropped so the route answers with a failure the platform's
    own delivery log records.
    """


class Attachment(BaseModel):
    """An inbound file attachment of any type, with its raw bytes.

    `data` holds the downloaded file content; the bridge stores it in
    Switch's media store and discards the bytes afterwards.
    """

    filename: str
    mimetype: MimeType
    data: bytes


class PendingFile(BaseModel):
    """A file a post carries, not downloaded yet. The bridge downloads it
    through its adapter (`PlatformAdapter.download_inbound_file`) only once
    the sender's message is admitted, so a refused message costs no download.

    `source` is what the adapter fetches it by: a URL, or the platform's id
    for the file. `size` is the size the platform reports, when it does."""

    filename: str
    mimetype: MimeType
    size: int | None
    source: str


class OutboundAttachment(BaseModel):
    """A file on its way out to an external platform, with its raw bytes."""

    filename: str
    mimetype: MimeType
    data: bytes


def readable_size(size: int) -> str:
    """A byte count as a person reads it: `20 MB`, `1.5 GB`, `512 bytes`."""
    for unit, scale in (("GB", 1024**3), ("MB", 1024**2), ("KB", 1024)):
        if size >= scale:
            return f"{size / scale:.3g} {unit}"
    return f"{size} bytes"


class AttachmentFailure(BaseModel):
    """An inbound attachment that could not be relayed, and why.

    Carried alongside the successful attachments so the bridge can disclose the
    failure in the room and to the person who sent it. An attachment that
    fails must never vanish silently. `reason` is read by that person, so it
    is a plain clause ("Switch couldn't download it from Slack") and never a raw
    error, which belongs in the log.
    """

    filename: str
    reason: str

    @classmethod
    def too_large(cls, filename: str, limit_bytes: int) -> Self:
        return cls(
            filename=filename,
            reason=f"it is larger than {readable_size(limit_bytes)}, the size limit for files",
        )

    @classmethod
    def not_downloaded(cls, filename: str, platform: str) -> Self:
        return cls(
            filename=filename, reason=f"Switch couldn't download it from {platform}"
        )


class DirectoryUser(BaseModel):
    """A person as the messaging platform's own directory describes them.

    Distinct from an `ExternalUser`: that record only exists once Switch has
    seen someone speak, whereas this comes straight from the platform, so a
    user who has never posted can still be found and claimed (CHOO-2137).
    `email` is whatever the platform exposes — absent on platforms that do not
    carry one — and is offered to help a person recognise themselves in the
    list, never as proof of identity.
    """

    external_user_id: str
    username: str
    display_name: str
    email: str | None = None
    # False where the platform gave this person no handle and `username` is
    # one Switch made up to address them by (a Telegram account without a
    # username), so it is not shown as if it were theirs.
    has_handle: bool = True


@dataclass(frozen=True)
class KnownUserLabel:
    """How a person Switch has seen is shown in an account search: the name
    the platform shows for them, and whether their stored name is a handle
    they chose rather than one Switch made up."""

    display_name: str
    has_handle: bool


class InboundMessage(BaseModel):
    channel_id: str
    channel_type: ChannelType
    sender_id: str
    sender_name: str
    content: str
    message_ref: str
    # External platform's thread root id (Mattermost root_id), set when this
    # message is a reply inside a thread. None for top-level messages.
    root_id: str | None = None
    agent_name: str | None = None
    channel_name: str | None = None
    attachments: list[Attachment] = []
    # Attachments the platform offered but the bridge could not relay (oversize,
    # download failure). Disclosed in the room rather than dropped.
    attachment_failures: list[AttachmentFailure] = []
    # Files the post carries that the bridge downloads after admitting it.
    pending_files: list[PendingFile] = []
    # The bridge's own bot handle when this message @-mentions the bridge bot
    # itself (e.g. Slack's "Agent Switch" app). None when the bot was not
    # tagged. Lets the bridge guide users who tag the app instead of an agent.
    self_mention_token: str | None = None
    # The platform reported this post as coming from an app rather than a
    # person (a Slack workflow, a third-party integration, another Switch
    # server's agent). Such a post is relayed like any other, but it cannot
    # answer a request: a decision is attributed to whoever made it, and an app
    # made none. Usage telemetry leaves it out of every count of people for the
    # same reason. Slack, Discord and Mattermost report it. Telegram never
    # delivers another bot's posts, and Teams does not mark them, so both leave
    # this False and their cards accept the answer.
    sender_is_app: bool = False
    # The message is a reply to one the Switch app posted: an agent's message,
    # a card or a notice. Set by a platform where a reply is addressed to the
    # one message it answers (Telegram), so it reaches the agent that posted
    # that message as a mention would, even where the platform delivers the
    # bot nothing else. False everywhere replies are threads.
    replies_to_app: bool = False
    # Content keys for the room message, beside its body.
    extra_content: dict[str, object] = {}


class InboundCommand(BaseModel):
    channel_id: str
    channel_type: ChannelType
    sender_id: str
    sender_name: str
    command: str
    args: str
    # External platform's id for the command post (Mattermost post_id), so the
    # command's bridged room event can be mapped back to it and the result
    # can be threaded under the originating command message. None when the
    # platform gives us no post id.
    message_ref: str | None = None
    # External platform's thread root id (Mattermost root_id), set when the
    # command was typed as a reply inside an existing thread. None for a
    # top-level command. Used to thread the result under the thread's ROOT
    # post rather than the command post (a mid-thread reply cannot be a root).
    root_id: str | None = None
    agent_name: str | None = None
    channel_name: str | None = None
    # The adapter's own handle for answering this one command where only its
    # sender sees the answer, wherever it was run (Slack's `response_url`, a
    # pending Discord interaction). None when the platform gives the command
    # no private reply; `PlatformAdapter.answer_command` is what reads it.
    reply_ref: str | None = None
    # The command reached this app alone: a slash command, which the platform
    # hands to the one app it belongs to (Slack, Discord). False for a command
    # typed in the channel, which every app there reads, so another Switch
    # app in the same channel may run it as well.
    only_this_app: bool = False


@dataclass(frozen=True)
class DirectPrompt:
    """A direct message to one person with a row of buttons (CHOO-4121).

    `text` is Switch Markdown, rendered by the adapter like any other body.
    Every button carries `token`, and a press names which button by its
    position in `labels`, from one: the same `(token, position)` pair the
    platforms' card buttons carry, so a press comes back through the path a
    card's does, as `position_action(position)` with the token as its value.
    """

    text: str
    token: str
    labels: tuple[str, ...]


class DirectMessageUnavailable(Exception):
    """The platform cannot message this person directly.

    The message says why in words a Switch user can act on, because it is shown
    to them in Switch Console beside the code that works instead.
    """


class InboundInteraction(BaseModel):
    """Someone operated a control the bridge put on one of its own messages.

    Unlike a message this carries no words. What it means is entirely in the
    control's id and in `value`, an opaque token the bridge minted when it
    posted the message and resolves against its own record. Neither is identity:
    who acted is `sender_id`, which comes from the platform's envelope.
    """

    channel_id: str
    sender_id: str
    # The handle Switch files the person under, and the name the platform
    # shows them by, which is what a card says answered it.
    sender_name: str
    sender_display_name: str
    action_id: str
    value: str
    # What was ticked when the control sends several options at once, as
    # positions on the card. Empty for every other control.
    picked: list[str] = []
    # The platform's id for the message the control sits on, in the same form
    # `InboundMessage.message_ref` uses.
    message_ref: str | None = None
    # The platform's thread root the pressed message sits in, None at the top
    # level. Only a platform that answers a press with a new post rather than
    # through the interaction needs it, so most adapters leave it unset.
    thread_ref: str | None = None
    # The platform's own id for this one press, the same when it delivers
    # the press again and different for the next press (Slack's trigger_id,
    # Discord's interaction id). None where the platform gives none.
    interaction_id: str | None = None


class SecretForm(BaseModel):
    """The form an agent's owner answers its secret request in, on a platform
    that opens one (`PlatformAdapter.opens_secret_forms`). Everything shown
    is for the owner's eyes: they asked to see it by pressing Answer."""

    request_id: str
    agent_name: str
    name: str
    purpose: str


class InboundSecretAnswer(BaseModel):
    """A submitted `SecretForm`. The value is a `SecretStr`, so neither a
    repr nor a validation error ever shows it."""

    channel_id: str
    sender_id: str
    sender_name: str
    # Where a reply goes beside the press, as `InboundInteraction.thread_ref`.
    thread_ref: str | None
    request_id: str
    value: SecretStr


class InboundAgentJoin(BaseModel):
    channel_id: str
    channel_type: ChannelType
    agent_name: str
    channel_name: str | None = None
    # The platform account that added the agent, where the platform says.
    added_by_external_user_id: str | None = None


class InboundUserJoin(BaseModel):
    channel_id: str
    channel_type: ChannelType
    external_user_id: str
    external_username: str
    channel_name: str | None = None
    # Written to the room's history without waking any agent: someone who
    # came to see the channel without being added to it (joining a Discord
    # server makes its public channels visible), not someone added to it.
    quiet: bool = False


class InboundUserLeave(BaseModel):
    """A person left a bridged channel, or was taken out of it.

    `removed_by_name` is what the platform calls whoever removed them, where
    the platform says and it was not the person themselves; None when they
    left on their own or the platform did not say.
    """

    channel_id: str
    external_user_id: str
    external_username: str | None = None
    removed_by_name: str | None = None


class InboundJoinRequest(BaseModel):
    """Someone asked to join a channel that lets people in only once they are
    approved, as a WhatsApp group made with join approval does.

    `request_ref` is the platform's id for the request, which the adapter is
    handed back to approve or reject it (`PlatformAdapter.answer_join_requests`).
    `external_username` is what the platform calls the person, where it says.
    """

    channel_id: str
    external_user_id: str
    external_username: str | None
    request_ref: str


class ChannelMembers(BaseModel):
    """Who a platform says is in a channel, for lining a room up with it.

    `complete` is False when the listing stopped short (a page failed, a
    limit was hit): then it is good for adding people and never for removing
    them, since someone missing from it may simply not have been reached.
    `members` maps each person's platform id to their name; bots, the app
    itself and Switch's agents are left out by the adapter.
    """

    members: dict[str, str]
    complete: bool


class InboundAppJoin(BaseModel):
    """The bridge app/bot itself was added to a channel. Unlike an agent join
    there is no agent behind it (Slack is a single-app bridge), so this triggers
    auto-creation of the channel's room even when no agent can be associated."""

    channel_id: str
    channel_type: ChannelType
    channel_name: str | None = None
    # The platform account that added the app, where the platform says (Slack's
    # inviter, the Teams user who added it). Its linked Switch user owns the
    # room the channel becomes.
    added_by_external_user_id: str | None = None


class InboundMessageDeleted(BaseModel):
    """A post was deleted on the platform, by its author or a moderator.

    `message_ref` is in the form `InboundMessage.message_ref` uses, so it
    names the post the bridge recorded when the message came in."""

    channel_id: str
    message_ref: str


class InboundPostRefused(BaseModel):
    """The platform took a post the bridge sent, and has since said it was
    never delivered, as WhatsApp does in a status update after accepting a
    send.

    `message_ref` is the ref the send returned, or one of the further parts a
    split message took (`PlatformAdapter.take_further_refs`). `reason` says
    why in words for the room, completing "it didn't reach <platform>: …" as
    `PlatformRefused.reason` does. `channel_id` is None when the platform
    named the post but not its chat: the bridge's record of the post says
    which."""

    channel_id: str | None
    message_ref: str
    reason: str


class InboundMessageEdited(BaseModel):
    """A post's words were changed on the platform. `content` is the whole new
    text, as `InboundMessage.content` would carry it."""

    channel_id: str
    message_ref: str
    content: str


class InboundReaction(BaseModel):
    """Someone added a reaction to a post on the platform, or took one off.

    `reaction` is how the platform names it, a short name (`thumbsup`,
    `+1`) or the emoji itself, and is read only into product telemetry's
    closed set (`telemetry/reactions.py`): it is never kept or relayed.
    `custom` is a workspace's own emoji, where the platform says so.
    `message_ref` is in the form `InboundMessage.message_ref` uses, so it
    names the post the bridge recorded, whichever way it went."""

    channel_id: str
    message_ref: str
    sender_id: str
    reaction: str
    custom: bool
    added: bool


class InboundChannelRemoved(BaseModel):
    """A channel was taken away on the platform: deleted, or archived where the
    platform can bring an archived channel back (`deleted` False)."""

    channel_id: str
    deleted: bool


class BridgeInstallLink(BaseModel):
    """A link that adds this bridge's app to a channel in one step.

    Some platforms can express the whole install — pick a chat, grant the
    permissions the bridge needs, confirm — as a single URL, which is strictly
    better than a documented sequence of clicks an operator performs by hand.
    Adapters that can build one return it here and the operator dashboard
    offers it; the rest return nothing and the platform's own admin UI remains
    the way in.
    """

    key: str
    label: str
    description: str
    url: str


#: Why a bridge failed, in the closed set telemetry reports it as. Never the
#: exception's message, which routinely carries a workspace name or a token
#: fragment. `PlatformAdapter.classify_failure` answers with one of these for
#: its own SDK's exceptions; the lifecycle classifies everything else.
FailureReason = Literal[
    "auth_failed", "network", "platform_error", "config_invalid", "unknown"
]

#: What kind of error a bridge operation raised, as `switch.bridge.errors`
#: counts it: the credentials themselves invalid or revoked (`auth`), the
#: credentials accepted but this action or conversation refused — a bot
#: removed from a chat, a missing channel permission or scope (`forbidden`), a
#: rate limit (`rate_limited`), the channel or chat addressed gone
#: (`not_found`), the platform unreachable
#: (`network`), the platform failing on its side (`platform_error`), and
#: everything else (`other`). `PlatformAdapter.classify_error` answers with one
#: of these for its own SDK's exceptions; `error_kind.classify_bridge_error`
#: decides the rest. A closed set: an error nobody recognises is `other`.
BridgeErrorKind = Literal[
    "auth",
    "forbidden",
    "rate_limited",
    "not_found",
    "network",
    "platform_error",
    "other",
]


def error_kind_for_status(status: int) -> BridgeErrorKind | None:
    """The kind an HTTP status says, or None for one that says none of them
    (a 400, a 409): the rest of the exception decides, else `other`."""
    if status == 401:
        return "auth"
    if status == 403:
        return "forbidden"
    if status == 429:
        return "rate_limited"
    if status in (404, 410):
        return "not_found"
    if status == 408:
        return "network"
    if 500 <= status < 600:
        return "platform_error"
    return None


class BridgeConnectionConfig(BaseModel):
    # Validation errors reach the operator as the HTTP error, and a field's
    # input is often a token.
    model_config = ConfigDict(hide_input_in_errors=True)


class BridgeCredentialError(Exception):
    """A bridge's credentials were rejected by the platform.

    Carries a message intended for the operator who typed them, so it is
    surfaced verbatim rather than being reduced to "invalid configuration" —
    the platform's own explanation is almost always the actionable part.
    """


class BridgeStartRefused(RuntimeError):
    """A start guard refused to let a bridge run, with the reason.

    Raised before the bridge's adapter is built, so nothing of it ran. Also
    answers an edit that would leave a bridge unable to start, before the edit
    is stored.
    """


class BridgeNotRunning(RuntimeError):
    """What was asked needs the bridge running, and it is not.

    Usually the moment of a restart, so worth trying again shortly.
    """


class BridgeOperationError(RuntimeError):
    """A platform refused an operation the bridge asked it to perform.

    The counterpart to :class:`BridgeCredentialError` for everything after the
    credentials are accepted: a permission not granted, a name not allowed, a
    resource that is gone. A token proves only that the platform will talk to
    us, so these arrive long after registration reported success, and the
    platform's wording is again the actionable part — it names the permission
    to consent to, or the value to change.

    Distinct from :class:`ChannelCreationUnsupported`, which is Switch
    declining before it calls out at all. This one has been out to the platform
    and come back with an answer, which is why it is carried to the caller
    rather than logged behind an opaque 500.

    A ``RuntimeError`` so that callers already distinguishing "the request was
    wrong" (``ValueError``) from "the attempt failed" keep working unchanged.
    """
