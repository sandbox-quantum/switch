"""What signal-cli says about a send, and the refusals made of it.

A send answers with one result per recipient: a direct message has one, a
group message one per member. When none succeeded, signal-cli answers with
an error instead (-4 when every failure was an untrusted identity, -5 when
every one was a rate limit, -1 otherwise), with the results in
`error.data.response`. A group signal-cli cannot send to at all is a -1 with
words only.

Nothing here keeps a phone number: a recipient is its ACI, and signal-cli's
own words are stripped of numbers before they are logged or shown.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from switch_core.bridges.collaboration.adapter import (
    PlatformRefused,
    PlatformThrottled,
    RefusalKind,
)
from switch_core.bridges.collaboration.signal.daemon import (
    INTERNAL_ERROR,
    IO_ERROR,
    RATE_LIMIT,
    UNTRUSTED_KEY,
    USER_ERROR,
    SignalDaemonError,
    SignalDaemonUnavailable,
)

SUCCESS = "SUCCESS"
UNREGISTERED = "UNREGISTERED_FAILURE"
IDENTITY = "IDENTITY_FAILURE"
RATE_LIMITED = "RATE_LIMIT_FAILURE"
NETWORK = "NETWORK_FAILURE"
INVALID_PRE_KEY = "INVALID_PRE_KEY_FAILURE"

#: How long a rate limit is waited out when Signal names no wait.
DEFAULT_RETRY_AFTER = 60.0
#: How long a send that failed on the way is waited out before it goes again.
TRANSIENT_RETRY_AFTER = 30.0
#: The longest a send held for a captcha waits before it is tried again,
#: whatever wait Signal named: the captcha may be solved long before, and
#: only a send that gets through takes the connection's attention down.
CAPTCHA_RETRY_AFTER = 300.0

_PHONE_NUMBER = re.compile(r"\+?\d[\d\s().-]{5,}\d")
_NOT_A_MEMBER = re.compile(r"is not a member in group", re.IGNORECASE)
_GROUP_NOT_FOUND = re.compile(r"group not found", re.IGNORECASE)
_NOT_ALLOWED = re.compile(r"not allowed to send message to group", re.IGNORECASE)
_NOT_REGISTERED = re.compile(r"is not registered", re.IGNORECASE)
#: signal-cli could not read a file's data address (`AttachmentHelper`).
_INVALID_DATA_URI = re.compile(r"Invalid data URI", re.IGNORECASE)


def redact_numbers(text: str) -> str:
    """`text` with anything that looks like a phone number taken out."""
    return _PHONE_NUMBER.sub("[number]", text)


@dataclass(frozen=True)
class RecipientResult:
    #: The recipient's ACI, or None where signal-cli gave none.
    aci: str | None
    type: str
    #: The challenge token of a rate limit Signal wants a captcha for.
    token: str | None
    retry_after: float | None

    @property
    def ok(self) -> bool:
        return self.type == SUCCESS


@dataclass(frozen=True)
class SendResult:
    timestamp: int
    results: list[RecipientResult]

    @property
    def failed(self) -> list[RecipientResult]:
        return [r for r in self.results if not r.ok]

    @property
    def delivered_to_nobody(self) -> bool:
        return bool(self.results) and all(not r.ok for r in self.results)


def read_send_result(result: object) -> SendResult:
    """A send's answer, or `ValueError` when it says no timestamp."""
    if not isinstance(result, Mapping):
        raise ValueError("signal-cli answered a send with no result")
    timestamp = result.get("timestamp")
    if not isinstance(timestamp, int):
        raise ValueError("signal-cli did not say when the message was sent")
    return SendResult(timestamp=timestamp, results=_results(result.get("results")))


def results_of_error(error: SignalDaemonError) -> list[RecipientResult]:
    """The per-recipient results an all-failed send's error carries."""
    data = error.data
    if not isinstance(data, Mapping):
        return []
    response = data.get("response")
    if not isinstance(response, Mapping):
        return []
    return _results(response.get("results"))


def _results(raw: object) -> list[RecipientResult]:
    if not isinstance(raw, list):
        return []
    results: list[RecipientResult] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        address = item.get("recipientAddress")
        uuid = address.get("uuid") if isinstance(address, Mapping) else None
        token = item.get("token")
        retry = item.get("retryAfterSeconds")
        results.append(
            RecipientResult(
                aci=uuid if isinstance(uuid, str) and uuid else None,
                type=str(item.get("type") or ""),
                token=token if isinstance(token, str) and token else None,
                retry_after=float(retry)
                if isinstance(retry, int | float) and retry > 0
                else None,
            )
        )
    return results


class SignalRefused(PlatformRefused):
    """Signal, or signal-cli, would refuse the same send again."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        channel_reachable: bool,
        kind: RefusalKind,
        gone: bool,
    ) -> None:
        super().__init__(message, reason=reason, channel_reachable=channel_reachable)
        self.kind: RefusalKind = kind
        #: The group is gone for this account: it left or was removed, or
        #: the account never knew it. Only ever for a group.
        self.gone = gone


class SignalThrottled(PlatformThrottled):
    """Signal asked for a wait, or the send failed on the way; nothing of
    it went out, and it goes again after `retry_after`."""

    def __init__(
        self, message: str, *, retry_after: float, captcha_token: str | None
    ) -> None:
        super().__init__(message, retry_after=retry_after)
        #: Set when Signal wants a captcha solved before it takes more.
        self.captcha_token = captcha_token


def throttled_by(results: list[RecipientResult], what: str) -> SignalThrottled:
    """The wait a set of rate-limited results asks for; for a captcha, no
    longer than `CAPTCHA_RETRY_AFTER`."""
    waits = [r.retry_after for r in results if r.retry_after is not None]
    token = next((r.token for r in results if r.token), None)
    retry_after = max(waits) if waits else DEFAULT_RETRY_AFTER
    if token:
        retry_after = min(retry_after, CAPTCHA_RETRY_AFTER)
    reason = (
        "Signal wants a captcha solved before this account sends more"
        if token
        else "Signal is rate limiting this account"
    )
    return SignalThrottled(
        f"{reason}; sending {what} again in {retry_after:.0f}s",
        retry_after=retry_after,
        captcha_token=token,
    )


def refusal_of(error: SignalDaemonError, *, group: bool, what: str) -> Exception:
    """What a send's error means: `SignalRefused` for one that would happen
    again, `SignalThrottled` for one to wait out (signal-cli down behind its
    proxy among them), and the error itself for anything else (an unknown
    account, a call signal-cli did not take)."""
    if isinstance(error, SignalDaemonUnavailable):
        return SignalThrottled(
            f"The Signal daemon is down or starting ({error.message}); sending "
            f"{what} again in {TRANSIENT_RETRY_AFTER:.0f}s",
            retry_after=TRANSIENT_RETRY_AFTER,
            captcha_token=None,
        )
    results = results_of_error(error)
    words = redact_numbers(error.message)
    if error.code == INTERNAL_ERROR and _INVALID_DATA_URI.search(error.message):
        return SignalRefused(
            f"signal-cli refused {what}: {words}",
            reason="Signal couldn't read a file it carried.",
            channel_reachable=True,
            kind="permanent",
            gone=False,
        )
    if error.code == RATE_LIMIT or (
        results and all(r.type == RATE_LIMITED for r in results)
    ):
        return throttled_by(results, what)
    if error.code == USER_ERROR and not results:
        if _NOT_A_MEMBER.search(error.message) or _GROUP_NOT_FOUND.search(
            error.message
        ):
            return SignalRefused(
                f"signal-cli refused {what}: {words}",
                reason="Switch's Signal account is no longer in this group.",
                channel_reachable=False,
                kind="permanent",
                gone=True,
            )
        if _NOT_ALLOWED.search(error.message):
            return SignalRefused(
                f"signal-cli refused {what}: {words}",
                reason=(
                    "only the group's admins can send messages in this Signal "
                    "group. Make Switch's number an admin, or let everyone send."
                ),
                channel_reachable=False,
                kind="bounded",
                gone=False,
            )
        if _NOT_REGISTERED.search(error.message):
            return SignalRefused(
                f"signal-cli refused {what}: {words}",
                reason="that Signal account no longer exists.",
                channel_reachable=False,
                kind="permanent",
                gone=False,
            )
    if results and all(r.type == UNREGISTERED for r in results):
        return SignalRefused(
            f"signal-cli refused {what}: every recipient is unregistered",
            reason=(
                "nobody in this chat has a Signal account any more."
                if group
                else "that Signal account no longer exists."
            ),
            channel_reachable=False,
            kind="permanent",
            gone=False,
        )
    if error.code in (UNTRUSTED_KEY, IO_ERROR, USER_ERROR) and (
        results or error.code != USER_ERROR
    ):
        return SignalThrottled(
            f"signal-cli could not deliver {what} ({words}); sending it again "
            f"in {TRANSIENT_RETRY_AFTER:.0f}s",
            retry_after=TRANSIENT_RETRY_AFTER,
            captcha_token=None,
        )
    return error
