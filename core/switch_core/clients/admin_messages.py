from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from typing import NamedTuple

# Content flag stamped on the no-session / busy-elsewhere auto-reply (see
# AgentRecipient.decide_message). Its first job is to mark a message as itself an
# auto-reply so that another offline agent addressed by it does NOT emit a
# second auto-reply — two session-less agents tagging each other would
# otherwise ping-pong identical "no session" replies forever. It also lets the
# usage snapshot tell a notice Switch posted under an agent's name from
# something the agent said. Riding as a field on the plain m.room.message
# keeps the reply rendering normally for humans.
AUTO_REPLY_FLAG = "com.switch.auto_reply"

# Content flag on a message Switch posts under an agent's own name that the
# agent did not write: its join greeting (a Switch Console chat's opening line
# included), a notice of something done on its behalf, its answer to a room
# command. It renders as the agent's message everywhere; the usage snapshot
# reads it to tell what an agent said from what Switch said for it.
SAID_FOR_AGENT_FLAG = "com.switch.said_for_agent"

# Marker stamped on the content of an admin/system `m.room.message`. Two jobs,
# mirroring AUTO_REPLY_FLAG:
#   1. It tells the collaboration bridge to render the message through the
#      adapter's native admin path (`admin_message`) — as the Switch app on
#      Slack, a Switch Admin bot on Mattermost — instead of as a normal
#      agent/user message.
#   2. Its mere presence marks the message as system-generated, so clients
#      (including the admin client itself) never react to it with warnings or
#      auto-replies.
# The marker rides as a field on a plain m.room.message whose body is the
# human-readable default text, so a reader that ignores the marker still
# renders it.
ADMIN_MARKER = "com.switch.admin"

# Marker for a message the Switch platform posts. Unlike ADMIN_MARKER it IS
# addressed to agents and expects action; the marker tells the bridge to
# render it as the Switch app and lets resolve_sender see sender_kind
# "platform". Carried as a content field on a plain m.room.message.
#
# Value: {} for the platform's own message, or {"on_behalf_of": {"user_id",
# "name"}} when it speaks with a person's authority (a template's kickoff).
# With an "agent_id" as well, the message speaks for that agent: a kickoff in
# a room an agent created. The authority is per message: the addressed
# agent's policy is evaluated for that person or agent when the event
# arrives, and nothing is granted beyond it. Only server-side code writes
# the marker.
PLATFORM_MARKER = "com.switch.platform"

# Set by the collaboration bridge on a message the platform reported as posted
# by an app (a workflow, an integration, another Switch server's agent) rather
# than a person. Only the bridge writes it; Slack, Discord and Mattermost report
# it. Following the conversation (`delivery/conversation.py`) never delivers
# such a message, and usage telemetry counts its sender as a bot, not a person.
SENDER_IS_APP_MARKER = "com.switch.sender_is_app"

# Set by the collaboration bridge on a person's message that answered an
# approval card, typed rather than pressed. The card has taken the answer, so
# following the conversation (`delivery/conversation.py`) does not deliver it
# to an agent as well; the room still sees it.
CARD_ANSWER_MARKER = "com.switch.card_answer"


# On a `RELAY_FAILED` notice: the id of the agent whose own message did not
# reach the messaging app. That agent, and no one else, is addressed by the
# notice (`AddressingResolver.addressed_without_lookup`), which is the one
# exception to "an admin message addresses nobody": an agent is otherwise never
# told that the people it is talking to did not see what it said.
RELAY_FAILED_ABOUT_KEY = "com.switch.relay_failed_about"

# On an `AGENT_SECRET_REQUEST` notice that answers an agent's request for a
# secret: the id of the agent that asked. That agent alone is addressed, as by
# `RELAY_FAILED_ABOUT_KEY` (`notice_addressed_to`).
SECRET_REQUEST_FOR_KEY = "com.switch.secret_request_for"

# On the `AGENT_SECRET_REQUEST` notice that an agent asked: the request's id,
# which a platform that opens forms draws an Answer button for
# (`agent_secrets/forms.py`).
SECRET_REQUEST_KEY = "com.switch.secret_request"

# On both notices, for Switch Console to draw the owner's form under the first
# and its outcome once the second arrives: {"request_id", "agent_id",
# "state": "asked", "granted" or "declined"}, and "expires_at" (ISO-8601) on
# the one that asked. The answer also carries "brief", the line a collaboration
# bridge posts in place of the agent-facing body.
SECRET_REQUEST_STATE_KEY = "com.switch.secret_request_state"


# On the notice asking an owner to confirm a change an agent asked for
# (`agent_change_requests`): {"agent": <name>, "nonce": <request nonce>,
# "owner_id", "owner": who may answer it, "text": the notice as drawn with
# buttons, "expires_at": epoch seconds}. With ADMIN_MARKER, a press on one of
# its buttons (Approve, Drop, or Ask again once it expired) runs
# `!agent-change <agent> confirm|drop|again <nonce>` as the presser.
AGENT_CHANGE_KEY = "com.switch.agent_change"

# On each message that moves such a notice on (an `!agent-change` answer, the
# expiry announcement, a newer request replacing it): {"notice_event_id": <the
# notice>, "agent", "nonce": as on the notice, "state": "waiting", "expired" or
# how it ended, "text": the notice as it now reads, "expires_at": epoch
# seconds, waiting only}, so the notice can be edited to that state.
AGENT_CHANGE_SETTLED_KEY = "com.switch.agent_change_settled"

# On an agent's request for a person's approval (a change, a secret, a
# deletion) that tags them by their account on the room's platform:
# {"handle": the account written as `@handle` in the text, "name": their
# Switch name}, for Switch Console to show the name in place of the handle.
APPROVER_MENTION_KEY = "com.switch.approver_mention"


class OnBehalfOf(NamedTuple):
    """Whose authority a platform message carries.

    A person, or an agent when ``agent_id`` is set. For an agent, ``user_id``
    is its owner and ``name`` is the agent's name. The distinction matters to
    addressing: a message for an agent is judged as that agent speaking, so
    it cannot wake an agent that answers only its owner.
    """

    user_id: str
    name: str
    agent_id: str | None = None

    @property
    def label(self) -> str:
        """How a message names whom it speaks for: by name, never as a
        mention. A person's Switch name is not their handle on any platform,
        so `@` before it would mention nobody (or, read back by Switch, an
        agent of that name); the bridge that relays the message mentions
        them by the account they claimed there. An agent's mention would
        address it, and it would wake on the kickoff of the room it has just
        created."""
        return self.name


def platform_replies_in_channel(content: Mapping[str, object]) -> bool:
    """Whether a platform message asks the agents it addresses to answer in
    the channel rather than in its thread. A template's kickoff sits in a
    thread only to keep the channel to one line; the work belongs at the top
    level, where a person would have started it.
    """
    marker = content.get(PLATFORM_MARKER)
    return isinstance(marker, dict) and marker.get("reply_in_channel") is True


def platform_on_behalf_of(content: Mapping[str, object]) -> OnBehalfOf | None:
    """The person behind a platform-marked event, or None for a bare platform
    message or an event without the marker."""
    marker = content.get(PLATFORM_MARKER)
    if not isinstance(marker, dict):
        return None
    person = marker.get("on_behalf_of")
    if not isinstance(person, dict):
        return None
    user_id = person.get("user_id")
    name = person.get("name")
    if not isinstance(user_id, str) or not user_id:
        return None
    agent_id = person.get("agent_id")
    return OnBehalfOf(
        user_id,
        name if isinstance(name, str) and name else user_id,
        agent_id if isinstance(agent_id, str) and agent_id else None,
    )


def named_as_a_word(label: str, body: str) -> re.Match[str] | None:
    """Where `body` first names someone called `label` on its own: not as
    part of a longer word, a handle or an address (an agent called "MaxBot"
    beside a person called "Max")."""
    return re.search(rf"(?<![\w@.]){re.escape(label)}(?![\w])", body)


class AdminMessageType(StrEnum):
    """The kind of admin/system message, carried in the marker so a bridge
    adapter can special-case rendering per platform. Adapters that do not
    special-case a type fall back to rendering the default text."""

    ABSENT_AGENT = "absent_agent"
    UNREACHABLE_ROLE = "unreachable_role"
    COMMAND_RESULT = "command_result"
    # A command result for a command that changed the room: an agent or person
    # added or removed, an alias, the routing, its admins. A platform that
    # answered the command privately (Teams' `/` menu) tells the room too.
    ROOM_CHANGE = "room_change"
    SELF_MENTION_UNALIASED = "self_mention_unaliased"
    NO_AGENTS = "no_agents"
    RUN_NOTICE = "run_notice"
    TRUST_BLOCKED = "trust_blocked"
    TRUST_REDACTED = "trust_redacted"
    TRUST_ALERTED = "trust_alerted"
    TRUST_ERRORED = "trust_errored"
    # A message Switch would not write: too long, or sent too fast.
    MESSAGE_REFUSED = "message_refused"
    AGENT_LIFECYCLE = "agent_lifecycle"
    AUTO_ROUTE_UNAVAILABLE = "auto_route_unavailable"
    # A change an admin made to the room's settings, told in the room.
    ROOM_SETTINGS_NOTICE = "room_settings_notice"
    # Who a room was made with, or who was added to it since, told in a room
    # no messaging app carries (`RoomService.tell_added`).
    ROOM_MEMBERSHIP = "room_membership"
    # A person's message or command refused because its room is frozen or
    # archived (`room_read_only.py`), told to them.
    ROOM_READ_ONLY = "room_read_only"
    # A file a person posted that never reached the room (too large, or the
    # platform would not hand it over), told to them.
    ATTACHMENT_NOT_RELAYED = "attachment_not_relayed"
    # A room message that did not reach the room's messaging app as it was
    # sent: refused there, or a card shown as its text alone. It is the room's
    # half of the failure and is not relayed to the app, which either has a
    # stand-in for the message already or takes nothing at all. With
    # `RELAY_FAILED_ABOUT_KEY` it addresses the agent whose message it was.
    RELAY_FAILED = "relay_failed"
    # Something someone has to do on the messaging app before Switch can post
    # in the room's channel, such as adding the app to a Teams private channel
    # Switch has just made.
    CHANNEL_SETUP = "channel_setup"
    # An agent asked its owner for a secret, or the owner answered it
    # (`agent_secrets/requests.py`). Names no secret and no purpose.
    AGENT_SECRET_REQUEST = "agent_secret_request"


def relay_failure_about(content: Mapping[str, object]) -> str | None:
    """The agent a `RELAY_FAILED` notice is about, or None for any other
    message, including one carrying the key without the admin marker: only
    Switch writes that marker, so only Switch can address an agent this way."""
    marker = content.get(ADMIN_MARKER)
    if (
        not isinstance(marker, dict)
        or marker.get("type") != AdminMessageType.RELAY_FAILED.value
    ):
        return None
    about = content.get(RELAY_FAILED_ABOUT_KEY)
    return about if isinstance(about, str) and about else None


def notice_addressed_to(content: Mapping[str, object]) -> str | None:
    """The one agent an admin notice addresses, by id, or None: a
    `RELAY_FAILED` notice's agent, or the agent an `AGENT_SECRET_REQUEST`
    answer is for. Only Switch writes the admin marker, so only Switch can
    address an agent this way."""
    about = relay_failure_about(content)
    if about is not None:
        return about
    marker = content.get(ADMIN_MARKER)
    if (
        not isinstance(marker, dict)
        or marker.get("type") != AdminMessageType.AGENT_SECRET_REQUEST.value
    ):
        return None
    asked = content.get(SECRET_REQUEST_FOR_KEY)
    return asked if isinstance(asked, str) and asked else None


def admin_extra_content(message_type: AdminMessageType | None) -> dict[str, object]:
    """The `extra_content` marker for an admin message. Carries the type (or
    None) so a bridge adapter can special-case rendering; its mere presence
    flags the message as system-generated."""
    return {ADMIN_MARKER: {"type": message_type.value if message_type else None}}
