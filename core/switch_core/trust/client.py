"""Switch Trust: a guardrails service checked before a message is sent.

Calls the guardrails external processor's check-only endpoint — a
provider-agnostic `messages` array in, a block/allow verdict out, no LLM
provider in the loop. `NullTrustClient` is what runs when the feature is off
(`SwitchConfig.trust_enabled` is False): a client that always allows, so no
call site has to ask whether the feature is on — the same shape as
`telemetry/sink.py`'s `NullSink`.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, replace
from itertools import groupby
from typing import Any, Literal, Protocol
from urllib.parse import quote

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.session_scope import organization_session, tenant_session
from switch_core.db.stores.organization_trust_settings_store import (
    OrganizationTrustSettingsStore,
)
from switch_core.file_text import TRUST_FILE_TEXT_LIMIT
from switch_core.keys import Keyring
from switch_core.logging_context import current_log_context
from switch_core.observability.catalogue import TRUST_CHECK_FAILURES
from switch_core.observability.metrics import metrics
from switch_core.security_events import SecuritySignal, log_security_event
from switch_core.trust.identity import TrustAgent, agent_fingerprint

logger = logging.getLogger(__name__)

# The most of one message sent to Switch Trust, for the reason a file's text
# is capped (`TRUST_FILE_TEXT_LIMIT`): a check must answer within
# `switch_trust_timeout_seconds`, and a check that times out lets the message
# through. Without the cap, padding a message would make its check time out
# on purpose. A message cut here carries a visible note that only the start
# of it was checked, and a WARNING is logged.
TRUST_MESSAGE_TEXT_LIMIT = TRUST_FILE_TEXT_LIMIT

Role = Literal["user", "assistant"]

# The agent identity a check carries when no agent wrote the message: a
# person's message, relayed from a platform or sent from a chat. A message an
# agent sends carries that agent's own identity (`TrustAgent`), the one the
# agent inventory describes (`trust/inventory.py`). `x-agent-session-id` (the
# room) and `x-agent-turn-id` (one per check) carry the per-call distinction.
_AGENT_NAME = "Switch Rooms Agents"

# The outcome a check settles on. "errored" covers both what the wire protocol
# calls GUARDRAIL_RESULT_OUTCOME_ERRORED (a detector itself failed, but the
# engine still answered) and what `check_message` reports when the HTTP call
# never completed at all — from a caller's perspective both are "this message
# was not cleanly checked," and both get the same non-blocking annotation.
#
# The wire values below follow the GUARDRAIL_RESULT_OUTCOME_<NAME> convention
# confirmed for OK and BLOCKED in the endpoint's README; REDACTED/ALERTED/
# ERRORED are inferred from the same naming and the documented severity order
# (Blocked > Redacted > Alerted > Errored > OK) — worth confirming once
# the external processor's REDACTED/ALERTED/ERRORED outcomes ship.
TrustOutcome = Literal["ok", "blocked", "redacted", "alerted", "errored"]

_OUTCOME_BY_WIRE_VALUE: dict[str, TrustOutcome] = {
    "GUARDRAIL_RESULT_OUTCOME_OK": "ok",
    "GUARDRAIL_RESULT_OUTCOME_BLOCKED": "blocked",
    "GUARDRAIL_RESULT_OUTCOME_REDACTED": "redacted",
    "GUARDRAIL_RESULT_OUTCOME_ALERTED": "alerted",
    "GUARDRAIL_RESULT_OUTCOME_ERRORED": "errored",
}

_REDACTION_PLACEHOLDER = "[redacted]"

_MAX_REDACTION_FINDINGS = 64


def _kmp_find_all(content: str, pattern: str) -> list[int]:
    if not pattern:
        return []
    lps = [0] * len(pattern)
    length = 0
    i = 1
    while i < len(pattern):
        if pattern[i] == pattern[length]:
            length += 1
            lps[i] = length
            i += 1
        else:
            if length != 0:
                length = lps[length - 1]
            else:
                lps[i] = 0
                i += 1
    positions = []
    i = 0
    j = 0
    while i < len(content):
        if content[i] == pattern[j]:
            i += 1
            j += 1
        if j == len(pattern):
            positions.append(i - j)
            j = lps[j - 1]
        elif i < len(content) and content[i] != pattern[j]:
            if j != 0:
                j = lps[j - 1]
            else:
                i += 1
    return positions


def _redact_spans(content: str, detected_strings: set[str]) -> str:
    n = len(content)
    diff = [0] * (n + 1)
    for detected in detected_strings:
        positions = _kmp_find_all(content, detected)
        for pos in positions:
            diff[pos] += 1
            diff[pos + len(detected)] -= 1
    covered = 0
    is_covered = []
    for i in range(n):
        covered += diff[i]
        is_covered.append(covered > 0)
    return "".join(
        _REDACTION_PLACEHOLDER if cov else "".join(content[i] for i in run)
        for cov, run in groupby(range(n), key=is_covered.__getitem__)
    )


class GuardrailsCheckError(RuntimeError):
    """A check did not complete: network error, timeout, non-2xx answer, or a
    settings read/decrypt failure before the request was even made."""


class GuardrailsRefusedError(GuardrailsCheckError):
    """Switch Trust answered, with an error status: `status_code`."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class GuardrailsTimeoutError(GuardrailsCheckError):
    """Switch Trust did not answer within the timeout."""


class TrustDeletionError(RuntimeError):
    """Switch Trust did not confirm it deleted what it holds for a session:
    network error, timeout, or an answer other than success or 404."""


class TrustSessionEraser(Protocol):
    async def delete_session(self, session_id: str) -> None:
        """Have Switch Trust delete everything it holds for `session_id`
        (the `x-agent-session-id` its checks were sent with: a room id).
        Raises `TrustDeletionError` unless it is gone."""
        ...


class GuardrailBlockedError(Exception):
    """A message was refused by the guardrails policy.

    Carries the verdict so a caller can tell the room or the agent why,
    without re-deriving it.
    """

    def __init__(self, result: TrustCheckResult, detail: str | None = None) -> None:
        self.result = result
        categories = (
            ", ".join(f.category for f in result.findings) or "policy violation"
        )
        message = f"blocked by Switch Trust ({categories})"
        if detail is not None:
            message = f"{message}: {detail}"
        super().__init__(message)


@dataclass(frozen=True)
class TrustFinding:
    """One detector hit. Deliberately narrower than the wire shape: no
    `detected_string` — that is often the sensitive text itself (an email, a
    secret), and this travels into log lines and blocked-message notices.
    (A REDACTED verdict's `detected_string`s are used once, inside
    `HttpTrustClient.check`, to build `redacted_content`, and never stored
    here.)"""

    category: str
    detector_name: str
    severity: str | None


@dataclass(frozen=True)
class TrustCheckResult:
    outcome: TrustOutcome
    policy_id: str | None
    policy_name: str | None
    findings: tuple[TrustFinding, ...] = ()
    # Set only when `outcome == "redacted"`: the checked content with each
    # finding's detected text swapped for a placeholder. `None` otherwise. A
    # REDACTED verdict whose detected text cannot all be found in the content
    # comes back as BLOCKED instead, so the original is never delivered.
    redacted_content: str | None = None
    # Set when only the start of the message was checked ("the first 20,000
    # characters"): the rest reached the room unchecked (`check_message`).
    checked_part: str | None = None

    @property
    def blocked(self) -> bool:
        return self.outcome == "blocked"


class TrustClient(Protocol):
    """Checks a message sent in workspace `tenant_id` against the policy its
    organization connected, if it connected one."""

    async def check(
        self,
        *,
        tenant_id: str,
        role: Role,
        content: str,
        room_id: str,
        agent: TrustAgent | None,
    ) -> TrustCheckResult: ...

    async def is_active(self, tenant_id: str) -> bool:
        """Whether a check in `tenant_id` would reach Switch Trust at all.
        Lets a caller skip work that only matters when it does, such as
        reading text out of attached files. Raises `GuardrailsCheckError` when
        that cannot be told; `trust_is_active` below is the fail-open
        wrapper."""
        ...


class NullTrustClient:
    """Off: every message is allowed, and no request is made."""

    async def is_active(self, tenant_id: str) -> bool:
        return False

    async def check(
        self,
        *,
        tenant_id: str,
        role: Role,
        content: str,
        room_id: str,
        agent: TrustAgent | None,
    ) -> TrustCheckResult:
        return TrustCheckResult(outcome="ok", policy_id=None, policy_name=None)


# How long settings read for a check are kept at most. A change made through
# the gateway reaches every process at once (`trust/signals.py`); this is for
# one whose signal was lost.
SETTINGS_MAX_AGE_SECONDS = 30.0


@dataclass(frozen=True)
class _Kept:
    # The client the organization's settings make, None for no check.
    checker: HttpTrustClient | None
    read_at: float


class DynamicTrustClient:
    """Checks each message against the policy its workspace's organization
    connected (`OrganizationTrustSettings`), read once per organization and
    kept until it changes.

    Unlike `HttpTrustClient`, built from fixed arguments, this follows each
    organization's settings as they change: a change made through the
    gateway (`gateway/organization_guardrails.py`) makes every process read
    that organization's settings again before its next check there (`forget`,
    `trust/signals.py`), with no restart. Settings older than
    `max_age_seconds` are read again too. A workspace in an organization with
    no policy, or in no organization at all, is not checked: `check` answers
    "ok" without a request, as `NullTrustClient` does.

    Every message an agent sends is checked, and reading the settings for each
    one was a transaction per message for a row that hardly ever changes.
    Which organization a workspace is in is kept for good: a workspace never
    moves to another. That it is in none is read again as settings are, since
    the revision that gives every workspace an organization may run while
    this process does.
    """

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        store: OrganizationTrustSettingsStore,
        keyring: Keyring,
        client: httpx.AsyncClient,
        timeout_seconds: float,
        server_id: str,
        max_age_seconds: float = SETTINGS_MAX_AGE_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._server_id = server_id
        self._store = store
        self._keyring = keyring
        self._client = client
        self._timeout_seconds = timeout_seconds
        self._max_age_seconds = max_age_seconds
        # Each workspace's organization, kept for good.
        self._organization_of: dict[str, str] = {}
        # When each workspace found in no organization was read so, and those
        # already logged as unchecked.
        self._no_organization: dict[str, float] = {}
        self._said_unchecked: set[str] = set()
        self._kept: dict[str, _Kept] = {}
        # Bumped for an organization by each `forget`, and the epoch by each
        # `forget_all`, so a read begun before either does not keep what it
        # read.
        self._generation: dict[str, int] = {}
        self._epoch = 0

    def forget(self, organization_id: str) -> None:
        """Read the organization's settings again before its next check: they
        changed."""
        self._kept.pop(organization_id, None)
        self._generation[organization_id] = self._generation.get(organization_id, 0) + 1

    def forget_all(self) -> None:
        """Read every organization's settings again: this process may have
        missed a change, as on reconnecting to the database."""
        self._kept.clear()
        self._no_organization.clear()
        self._epoch += 1

    async def is_active(self, tenant_id: str) -> bool:
        """True when `tenant_id`'s organization holds a policy `check` would
        call Switch Trust with."""
        return await self._current(tenant_id) is not None

    async def check(
        self,
        *,
        tenant_id: str,
        role: Role,
        content: str,
        room_id: str,
        agent: TrustAgent | None,
    ) -> TrustCheckResult:
        checker = await self._current(tenant_id)
        if checker is None:
            return TrustCheckResult(outcome="ok", policy_id=None, policy_name=None)
        return await checker.check(
            role=role,
            content=content,
            room_id=room_id,
            agent=(
                None
                if agent is None
                else CheckedAgent(
                    agent_id=agent_fingerprint(
                        self._server_id, tenant_id, agent.agent_id
                    ),
                    name=agent.label,
                )
            ),
        )

    async def _current(self, tenant_id: str) -> HttpTrustClient | None:
        organization_id = self._organization_of.get(tenant_id)
        if organization_id is not None:
            kept = self._kept.get(organization_id)
            if (
                kept is not None
                and time.monotonic() - kept.read_at < self._max_age_seconds
            ):
                return kept.checker
        else:
            read_at = self._no_organization.get(tenant_id)
            if (
                read_at is not None
                and time.monotonic() - read_at < self._max_age_seconds
            ):
                return None
        # The reads and the decrypt below are not network calls to Switch
        # Trust, so neither raises `GuardrailsCheckError` on its own — but a
        # stuck pool or an `UndecryptableError` from a key rotated out too
        # soon is exactly the kind of failure `check_message` exists to fail
        # open on, so anything either raises is folded into the same error.
        # Nothing is kept then, so the next check reads again.
        try:
            async with tenant_session(self._session_factory, tenant_id) as session:
                if organization_id is None:
                    epoch = self._epoch
                    read_at = time.monotonic()
                    organization_id = await self._store.organization_of(
                        session, tenant_id
                    )
                    if organization_id is None:
                        if self._epoch == epoch:
                            self._no_organization[tenant_id] = read_at
                        if tenant_id not in self._said_unchecked:
                            self._said_unchecked.add(tenant_id)
                            logger.warning(
                                "Workspace %s belongs to no organization, so no "
                                "Switch Trust policy checks its messages",
                                tenant_id,
                            )
                        return None
                    self._organization_of[tenant_id] = organization_id
                    self._no_organization.pop(tenant_id, None)
                generation = self._generation.get(organization_id, 0)
                epoch = self._epoch
                read_at = time.monotonic()
                settings = await self._store.get(session, organization_id)
            checker = (
                None
                if settings is None
                else HttpTrustClient(
                    base_url=settings.endpoint,
                    api_key=self._keyring.decrypt(settings.api_key_encrypted),
                    policy_id=settings.policy_id,
                    timeout_seconds=self._timeout_seconds,
                    client=self._client,
                )
            )
        except Exception as error:
            raise GuardrailsCheckError(
                f"Could not read Switch Trust settings: {error}"
            ) from error
        if (
            self._generation.get(organization_id, 0) == generation
            and self._epoch == epoch
        ):
            self._kept[organization_id] = _Kept(checker, read_at)
        return checker

    async def session_eraser(self, organization_id: str) -> HttpTrustClient | None:
        """The client `organization_id`'s own settings make, to delete what
        Switch Trust holds for its rooms, or None when it connected no policy
        and so nothing of it was sent there. Read now, not kept: an eraser
        outlives the settings when the organization it was made for is
        purged. Raises `GuardrailsCheckError` when the settings can't be
        read."""
        try:
            async with organization_session(
                self._session_factory, organization_id
            ) as session:
                settings = await self._store.get(session, organization_id)
            if settings is None:
                return None
            return HttpTrustClient(
                base_url=settings.endpoint,
                api_key=self._keyring.decrypt(settings.api_key_encrypted),
                policy_id=settings.policy_id,
                timeout_seconds=self._timeout_seconds,
                client=self._client,
            )
        except Exception as error:
            raise GuardrailsCheckError(
                f"Could not read Switch Trust settings: {error}"
            ) from error


@dataclass(frozen=True)
class CheckedAgent:
    """The agent a check is attributed to, as Switch Trust knows it: its
    fingerprint (`trust/identity.py`) and the name shown for it."""

    agent_id: str
    name: str


def header_text(text: str) -> str:
    """`text` without the characters no header value may carry: line breaks
    and other control characters, which would otherwise fail the request
    while it is built, before `check_message` could fail open. The rest goes
    out as UTF-8, which Switch Trust reads header values as."""
    return "".join(c for c in text if c.isprintable())


def _agent_headers(agent: CheckedAgent | None) -> dict[str, str]:
    if agent is None:
        return {"x-agent-name": _AGENT_NAME}
    return {"x-agent-id": agent.agent_id, "x-agent-name": header_text(agent.name)}


class HttpTrustClient:
    """Posts to `{base_url}/guardrails/check`. One client, reused.

    No history, no tool calls: v1 checks the one message being sent, as a
    `messages` array of length one. Raises `GuardrailsCheckError` on any
    failure — whether that is treated as blocking or fail-open is a decision
    for the caller (`check_message` below), not this client.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        policy_id: str,
        timeout_seconds: float,
        client: httpx.AsyncClient,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._url = self._base_url + "/guardrails/check"
        self._headers = {
            "Content-Type": "application/json",
            "x-guardrails-policy-id": policy_id,
            "x-flintai-api-key": api_key,
        }
        self._timeout_seconds = timeout_seconds
        self._client = client

    async def delete_session(self, session_id: str) -> None:
        """`DELETE {base_url}/guardrails/sessions/{session_id}`, with the
        same credentials as a check. 404 means Switch Trust holds nothing for
        the session, which is as good as deleted.

        The endpoint is provisional: Switch Trust has not yet published a
        deletion API, and this shape stands in for it until it does. Only
        this method should need to change."""
        url = f"{self._base_url}/guardrails/sessions/{quote(session_id, safe='')}"
        try:
            response = await self._client.delete(
                url,
                headers={**self._headers, "x-agent-session-id": session_id},
                timeout=self._timeout_seconds,
            )
        except httpx.HTTPError as error:
            raise TrustDeletionError(
                f"DELETE {url} failed: {type(error).__name__}: {error}"
            ) from error
        if response.status_code == 404 or 200 <= response.status_code < 300:
            return
        raise TrustDeletionError(
            f"DELETE {url} answered {response.status_code}: {response.text[:200]}"
        )

    async def check(
        self, *, role: Role, content: str, room_id: str, agent: CheckedAgent | None
    ) -> TrustCheckResult:
        payload = {"messages": [{"role": role, "content": content}]}
        fields = {
            **self._headers,
            **_agent_headers(agent),
            "x-agent-session-id": room_id,
            # One per check, not per logical "turn" a host might recognise —
            # Switch has no such id to hand it (see `TrustClient.check`'s
            # callers). Lets Switch Trust tell two checks apart; nothing here
            # relies on it being stable across retries.
            "x-agent-turn-id": str(uuid.uuid4()),
        }
        # Encoded here, as UTF-8: httpx would encode a `str` value as ASCII
        # and refuse an agent named `Café bot` while building the request.
        headers = {name.encode(): value.encode() for name, value in fields.items()}
        try:
            response = await self._client.post(
                self._url,
                json=payload,
                headers=headers,
                timeout=self._timeout_seconds,
            )
        except httpx.TimeoutException as error:
            raise GuardrailsTimeoutError(
                f"POST {self._url} did not answer within {self._timeout_seconds}s"
            ) from error
        except httpx.HTTPError as error:
            raise GuardrailsCheckError(f"POST {self._url} failed: {error}") from error
        if response.status_code >= 400:
            raise GuardrailsRefusedError(
                f"POST {self._url} answered {response.status_code}: "
                f"{response.text[:200]}",
                response.status_code,
            )
        try:
            body: dict[str, Any] = response.json()
        except ValueError as error:
            raise GuardrailsCheckError(
                f"POST {self._url} answered a non-JSON body"
            ) from error

        wire_outcome = str(body.get("outcome"))
        outcome = _OUTCOME_BY_WIRE_VALUE.get(wire_outcome)
        if outcome is None:
            logger.warning(
                "Switch Trust returned an unrecognised outcome %r; treating as "
                "'errored' rather than silently allowing it through",
                wire_outcome,
            )
            outcome = "errored"

        raw_findings = body.get("findings") or []
        findings = tuple(
            TrustFinding(
                category=finding.get("category", ""),
                detector_name=finding.get("detector_name", ""),
                severity=finding.get("severity"),
            )
            for finding in raw_findings
        )

        redacted_content = None
        if outcome == "redacted":
            detected_strings = {
                finding.get("detected_string") or "" for finding in raw_findings
            }
            if (
                not raw_findings
                or "" in detected_strings
                or len(detected_strings) > _MAX_REDACTION_FINDINGS
                or not all(detected in content for detected in detected_strings)
            ):
                logger.warning(
                    "Switch Trust asked for a redaction that cannot be applied "
                    "to the message; blocking it instead of delivering it unredacted"
                )
                outcome = "blocked"
            else:
                redacted_content = _redact_spans(content, detected_strings)

        return TrustCheckResult(
            outcome=outcome,
            policy_id=body.get("policy_id"),
            policy_name=body.get("policy_name"),
            findings=findings,
            redacted_content=redacted_content,
        )


def trust_annotation(result: TrustCheckResult) -> str | None:
    """A short, non-blocking note — the in-chat indicator for ALERTED and a
    degraded/errored check. A person's message carries it appended to its own
    body; an agent's send gets it as a separate notice threaded under the send
    (`AgentCore._post_trust_alert_notice`). Text rather than a platform
    reaction: `mark_activity` (the "working"/"queued" badge) is scoped to a
    specific agent's identity on platforms that track per-agent reactions, and
    a Switch Trust verdict belongs to no agent.
    A message checked only in part says so, whatever the verdict on the part
    checked. `None` for every other outcome, including BLOCKED (handled
    separately) and REDACTED (the redaction itself is the signal)."""
    if result.outcome == "blocked":
        return None
    if result.outcome == "errored":
        return "⚠️ _Switch Trust could not check this message_"
    notes = []
    if result.outcome == "alerted":
        categories = ", ".join(sorted({f.category for f in result.findings}))
        detail = categories or "policy alert"
        notes.append(
            f"⚠️  _Switch Trust flagged this message (not blocked - {detail})._"
        )
    if result.checked_part is not None:
        notes.append(
            f"⚠️ _Switch Trust checked only {result.checked_part} of this message; "
            "the rest was not checked._"
        )
    return "\n".join(notes) or None


def trust_redaction_notice(result: TrustCheckResult) -> str | None:
    """A notice for whoever sent a message Switch Trust redacted — without
    it, they have no way to know their own words were altered before anyone
    else saw them. `None` for every other outcome."""
    if result.outcome != "redacted":
        return None
    categories = ", ".join(sorted({f.category for f in result.findings}))
    detail = categories or "policy violation"
    return (
        f"⚠️ Part of your message ({detail}) was redacted by Switch Trust "
        "before it was delivered."
    )


async def check_message(
    client: TrustClient,
    sessions: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    role: Role,
    content: str,
    room_id: str,
    agent: TrustAgent | None,
) -> TrustCheckResult:
    """`client.check`, failing open: a Switch Trust outage degrades to
    unchecked messages rather than to no messaging at all. Logged loudly
    either way, since this is the one place that gap is visible, and counted
    by why (`TRUST_CHECK_FAILURES`): a timeout apart from other failures.
    Reported as `outcome="errored"` rather than `"ok"`, so callers give it
    the same quiet in-chat annotation as an engine-side error.

    Only the first `TRUST_MESSAGE_TEXT_LIMIT` characters are sent. The result
    then says so (`checked_part`, which `trust_annotation` turns into a note),
    and a redaction keeps the unchecked rest after the redacted start.

    A verdict other than `ok` is a security event (`record_verdict`). A
    blocked or redacted one is written to the audit log on `sessions` before
    this returns, so before the caller can deliver anything; if that write
    fails, its error propagates and nothing is delivered."""
    checked = content[:TRUST_MESSAGE_TEXT_LIMIT]
    unanswered = False
    try:
        result = await client.check(
            tenant_id=tenant_id,
            role=role,
            content=checked,
            room_id=room_id,
            agent=agent,
        )
    except GuardrailsTimeoutError:
        metrics().increment(TRUST_CHECK_FAILURES, {"reason": "timeout"})
        logger.warning(
            "Switch Trust did not answer in time; message allowed through "
            "unchecked in room %s",
            room_id,
            exc_info=True,
        )
        unanswered = True
        result = TrustCheckResult(outcome="errored", policy_id=None, policy_name=None)
    except GuardrailsCheckError as error:
        reason = "refused" if isinstance(error, GuardrailsRefusedError) else "error"
        metrics().increment(TRUST_CHECK_FAILURES, {"reason": reason})
        logger.warning(
            "Switch Trust check failed (%s); message allowed through unchecked "
            "in room %s",
            reason,
            room_id,
            exc_info=True,
        )
        unanswered = True
        result = TrustCheckResult(outcome="errored", policy_id=None, policy_name=None)
    if len(checked) < len(content) and not unanswered:
        checked_part = f"the first {TRUST_MESSAGE_TEXT_LIMIT:,} characters"
        logger.warning(
            "Switch Trust checked only %s of a %d-character message in room %s; "
            "the rest reaches the room unchecked",
            checked_part,
            len(content),
            room_id,
        )
        result = replace(
            result,
            checked_part=checked_part,
            redacted_content=(
                None
                if result.redacted_content is None
                else result.redacted_content + content[len(checked) :]
            ),
        )
    if result.outcome != "ok":
        await record_verdict(
            sessions, result, tenant_id=tenant_id, role=role, room_id=room_id
        )
    return result


# Verdicts that change what reaches the room, kept as audit rows. An alert
# or an error changes nothing, and during an outage every message is an
# error, so those are written to the log only.
_AUDITED_VERDICTS = {
    "blocked": AuditAction.TRUST_MESSAGE_BLOCKED,
    "redacted": AuditAction.TRUST_MESSAGE_REDACTED,
}


async def record_verdict(
    sessions: async_sessionmaker[AsyncSession],
    result: TrustCheckResult,
    *,
    tenant_id: str,
    role: Role,
    room_id: str,
) -> None:
    """A verdict other than `ok` as a security event: the policy, the room,
    the outcome, the sender's role and what each finding was, never the text
    it found or the message. The sender is whoever the request is for, from
    the log context.

    Blocked and redacted verdicts go to the workspace audit log, on a short
    session of their own: the check runs before the send's transaction
    opens, a block has no send at all, and the row is of the verdict, which
    stands whether or not the send that follows succeeds."""
    context = current_log_context()
    details = {
        "outcome": result.outcome,
        "policy_id": result.policy_id,
        "policy_name": result.policy_name,
        "role": role,
        "findings": [
            {
                "category": finding.category,
                "detector_name": finding.detector_name,
                "severity": finding.severity,
            }
            for finding in result.findings
        ],
    }
    action = _AUDITED_VERDICTS.get(result.outcome)
    if action is None:
        log_security_event(
            SecuritySignal.TRUST_VERDICT,
            tenant_id=tenant_id,
            actor_user_id=context.user_id,
            target_type="room",
            target_id=room_id,
            agent_id=context.agent_id,
            room_id=room_id,
            details=details,
        )
        return
    async with tenant_session(sessions, tenant_id) as session:
        await record_audit_event(
            session,
            tenant_id=tenant_id,
            actor_user_id=context.user_id,
            action=action,
            target_type="room",
            target_id=room_id,
            details={**details, "agent_id": context.agent_id},
        )
        await session.commit()


async def trust_is_active(client: TrustClient, tenant_id: str) -> bool:
    """`client.is_active`, failing towards checking: when the settings cannot
    be read, the caller goes on to check, and each check then fails open with
    the usual visible "could not check" annotation rather than the message
    quietly skipping Switch Trust."""
    try:
        return await client.is_active(tenant_id)
    except GuardrailsCheckError:
        logger.warning(
            "Could not tell whether Switch Trust is on; checking anyway",
            exc_info=True,
        )
        return True
