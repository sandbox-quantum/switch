"""What each of Meta's errors means for a message the WhatsApp bridge sends.

Meta answers almost every refusal with HTTP 400, so the status cannot tell a
throttle from a bad request from its own outage: the error code is what Meta
says to branch on. The codes and what each asks of the sender follow Meta's
list of Cloud API error codes
(https://developers.facebook.com/docs/whatsapp/cloud-api/support/error-codes).

Every failure lands in one of five outcomes, and each ends somewhere a person
can see: a refusal is told in the room, a throttle or an outage is waited out
and then handed back to be sent later.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, NamedTuple

from switch_core.bridges.collaboration.adapter import (
    PlatformRefused,
    PlatformThrottled,
)
from switch_core.bridges.collaboration.whatsapp.client import WhatsAppGraphError

#: "chat": nothing more reaches this person until something changes (they
#: write again, an admin fixes the account), so no stand-in is tried.
#: "post": only this message was refused; the chat still takes others.
#: "wait": a short throttle, waited out in place.
#: "defer": a throttle too long to wait out inside one delivery.
#: "outage": WhatsApp failing on its own side, waited out in place.
FailureKind = Literal["chat", "post", "wait", "defer", "outage"]


class SendFailure(NamedTuple):
    """What a refused send means, and why in words for the room.

    `reason` completes "it didn't reach WhatsApp: …", the sentence the bridge
    tells the room, as `PlatformRefused.reason` does."""

    kind: FailureKind
    reason: str


#: Throttles Meta asks to wait out and try again: its throughput limit, and
#: too many messages to the same person in a short time.
_WAIT_CODES = frozenset({130429, 131056, 131208})
#: Rate limits on the app or the business account as a whole, which last far
#: longer than a delivery should hold the room for.
_DEFER_CODES = frozenset({4, 17, 341, 80007})
#: Meta's own failures, each of which it says to try again after.
_OUTAGE_CODES = frozenset({1, 2, 131000, 131016, 133004, 131057, 2494100})
#: The access token is no longer accepted.
TOKEN_CODES = frozenset({0, 190})
#: The token works but lacks a permission the send needs.
_PERMISSION_CODES = frozenset({3, 10, 131005, *range(200, 300)})

TOKEN_REJECTED = (
    "WhatsApp rejected this connection's access token: it has expired or been "
    "revoked. A workspace admin needs to paste a new one into the WhatsApp "
    "connection's settings in Switch."
)
WINDOW_CLOSED = (
    "it's been more than 24 hours since this person last wrote to the WhatsApp "
    "number, and WhatsApp only lets a business write freely within 24 hours of "
    "the person's last message. It will go through once they write again; "
    "Switch doesn't send WhatsApp's template messages, the only kind allowed "
    "outside that window."
)
LEGACY_CHAT = (
    "this room was linked to the person's WhatsApp chat by an earlier release "
    "of Switch, which went by phone number. Switch now knows people by their "
    "WhatsApp user id, so this room no longer reaches them; writing to the "
    "number again brings them to their switch-buddy."
)
_PERMISSION_MISSING = (
    "the connection's access token doesn't have permission to send from this "
    "number. A workspace admin needs to paste in a token with the "
    "whatsapp_business_messaging permission, in the WhatsApp connection's "
    "settings in Switch."
)
_SENDING_LIMITED = (
    "WhatsApp is limiting how many messages this number may send, usually "
    "because earlier messages were blocked or reported. The number's quality "
    "rating in WhatsApp Manager says more."
)
_ACCOUNT_RESTRICTED = (
    "WhatsApp has restricted or disabled this business account for a policy "
    "violation. WhatsApp Manager says what to do."
)
_NOT_REGISTERED = (
    "this connection's business number isn't registered on WhatsApp's Cloud "
    "API, or has been deleted. An admin of the Meta business account needs to "
    "register it in WhatsApp Manager."
)

GROUP_SUSPENDED = (
    "WhatsApp has suspended the group for breaking its policies, so nothing "
    "can be sent to it until WhatsApp lifts the suspension."
)
GROUP_NOT_ELIGIBLE = (
    "WhatsApp doesn't let this number use groups. Groups need the number to "
    "have WhatsApp's blue tick (an Official Business Account), and aren't "
    "available on a number shared with the WhatsApp Business app."
)

#: Why WhatsApp would not do something to a group or one of its people,
#: completing "WhatsApp wouldn't …: …".
_GROUP_REASONS: Mapping[int, str] = {
    131203: "they haven't accepted WhatsApp's latest terms of service",
    131204: "the group is full: WhatsApp groups hold 8 people besides the business",
    131207: GROUP_SUSPENDED.rstrip("."),
    131208: "too many group changes in a short time; try again in a few minutes",
    131211: "this number has made as many groups as WhatsApp allows",
    131212: "they aren't in the group",
    131213: "their request to join is no longer open",
    131214: (
        "WhatsApp has paused making groups on this number for a while, because "
        "of the marketing messages it sent in the past week"
    ),
    131215: GROUP_NOT_ELIGIBLE.rstrip("."),
    131041: "the group no longer exists, or the business number isn't in it",
}


def group_failure_reason(code: Any, words: Any) -> str:
    """Why WhatsApp refused a group operation, from its error code and its
    own words, completing "WhatsApp wouldn't …: …"."""
    if isinstance(code, int) and code in _GROUP_REASONS:
        return _GROUP_REASONS[code]
    said = _sentence(str(words or "no reason given"))
    return f"{said} (code {code})" if code is not None else said


def first_error_reason(errors: Any) -> str:
    """`group_failure_reason` for the first of the errors a group webhook or
    answer carries."""
    first = errors[0] if isinstance(errors, list) and errors else {}
    if not isinstance(first, dict):
        first = {}
    details = (first.get("error_data") or {}).get("details")
    return group_failure_reason(
        first.get("code"), details or first.get("message") or first.get("title")
    )


_CHAT_REASONS: Mapping[int, str] = {
    131047: WINDOW_CLOSED,
    131026: (
        "WhatsApp couldn't deliver it to this person. Their number may no "
        "longer be on WhatsApp, their app may be too old, or they haven't "
        "accepted WhatsApp's latest terms."
    ),
    130403: (
        "this business has blocked the person on WhatsApp. Unblock them in "
        "WhatsApp Manager to write to them again."
    ),
    131042: (
        "WhatsApp says the business account's billing has a problem. An admin "
        "of the Meta business account needs to check its payment method in "
        "WhatsApp Manager."
    ),
    131030: (
        "the connection uses a WhatsApp test number, and this person isn't on "
        "its list of allowed recipients, or Switch doesn't know their phone "
        "number yet, which that list goes by (their next message gives it). "
        "Add them in the Meta app's WhatsApp settings, or connect a production "
        "number."
    ),
    130497: (
        "WhatsApp doesn't let this business account message people in this "
        "person's country."
    ),
    131021: "it was addressed to the business number itself.",
    131037: (
        "the business number's display name hasn't been approved by WhatsApp yet."
    ),
    131020: (
        "nobody has joined the WhatsApp group yet, and WhatsApp delivers "
        "nothing to a group with only the business in it."
    ),
    131041: (
        "the WhatsApp group no longer exists, or the business number is no "
        "longer in it."
    ),
    131207: GROUP_SUSPENDED,
    131048: _SENDING_LIMITED,
    131049: _SENDING_LIMITED,
    131064: _SENDING_LIMITED,
    368: _ACCOUNT_RESTRICTED,
    131031: _ACCOUNT_RESTRICTED,
    131045: _NOT_REGISTERED,
    133010: _NOT_REGISTERED,
    33: _NOT_REGISTERED,
}

_POST_REASONS: Mapping[int, str] = {
    131053: "WhatsApp couldn't take the file; its type may not be one WhatsApp supports.",
    131051: "WhatsApp doesn't support that kind of message.",
}


def send_failure(error: WhatsAppGraphError) -> SendFailure:
    """What Meta's refusal of a send means: see `FailureKind`.

    The code decides where Meta gave one this table knows; otherwise the HTTP
    status does, and an unknown 4xx is taken as a refusal of that message
    alone, in Meta's own words."""
    code = error.code
    if code in _WAIT_CODES:
        return SendFailure("wait", "WhatsApp is throttling messages from this number.")
    if code in _DEFER_CODES:
        return SendFailure(
            "defer", "WhatsApp's rate limit for this business account was reached."
        )
    if code in _OUTAGE_CODES:
        return SendFailure("outage", "WhatsApp is failing to take messages for now.")
    if code in TOKEN_CODES:
        return SendFailure("chat", TOKEN_REJECTED)
    if code in _PERMISSION_CODES:
        return SendFailure("chat", _PERMISSION_MISSING)
    if code is not None and code in _CHAT_REASONS:
        return SendFailure("chat", _CHAT_REASONS[code])
    if code is not None and code in _POST_REASONS:
        return SendFailure("post", _with_details(_POST_REASONS[code], error.details))
    if error.status == 401:
        return SendFailure("chat", TOKEN_REJECTED)
    if error.status == 403:
        return SendFailure("chat", _PERMISSION_MISSING)
    if error.status == 429:
        return SendFailure("wait", "WhatsApp is throttling messages from this number.")
    if error.status >= 500:
        return SendFailure("outage", "WhatsApp is failing to take messages for now.")
    return SendFailure("post", f"WhatsApp refused it: {_in_meta_s_words(error)}.")


def delivery_failure_reason(error: Mapping[str, Any]) -> str:
    """Why WhatsApp gave up on a message it had accepted, from the error a
    failed status carries, completing "it didn't reach WhatsApp: …".

    Meta has already stopped trying, so every code here is final for that
    message, including those that would have been worth a retry at send."""
    code = error.get("code")
    if code in TOKEN_CODES:
        return TOKEN_REJECTED
    if isinstance(code, int) and code in _CHAT_REASONS:
        return _CHAT_REASONS[code]
    details = (error.get("error_data") or {}).get("details")
    if isinstance(code, int) and code in _POST_REASONS:
        return _with_details(_POST_REASONS[code], details)
    words = error.get("message") or error.get("title") or "no reason given"
    return f"WhatsApp couldn't deliver it ({_sentence(str(words))}, code {code})."


class WhatsAppRefused(PlatformRefused):
    """WhatsApp declined a send and would decline it again, for the reason
    `failure` gives. The bridge tells the room; where only this message was
    refused (`channel_reachable`), it posts a stand-in in its place.

    `code` and `status` are Meta's answer (`from_graph`), and None for a send
    Switch refuses itself before asking Meta."""

    def __init__(
        self,
        message: str,
        failure: SendFailure,
        *,
        code: int | None,
        status: int | None,
    ) -> None:
        super().__init__(
            message,
            reason=failure.reason,
            channel_reachable=failure.kind == "post",
        )
        self.code = code
        self.status = status

    @classmethod
    def from_graph(
        cls, error: WhatsAppGraphError, failure: SendFailure
    ) -> WhatsAppRefused:
        return cls(str(error), failure, code=error.code, status=error.status)


class WhatsAppStillBusy(PlatformThrottled):
    """WhatsApp went on throttling a send, or failing on its own side, after
    the adapter waited as long as it waits inside one delivery, and nothing of
    the send went out. A `PlatformThrottled`, so the bridge sends the message
    later, after `retry_after`, rather than dropping it."""

    def __init__(self, message: str, *, kind: FailureKind, retry_after: float) -> None:
        super().__init__(message, retry_after=retry_after)
        self.kind = kind


def _in_meta_s_words(error: WhatsAppGraphError) -> str:
    said = _sentence(error.message)
    if error.code is not None:
        said = f"{said} (code {error.code})"
    return f"{said}: {error.details}" if error.details else said


def _with_details(reason: str, details: Any) -> str:
    return f"{reason} WhatsApp said: {_sentence(str(details))}." if details else reason


def _sentence(words: str) -> str:
    return words.strip().rstrip(".")
