"""Switch Trust's wire format and fail-open behaviour are ours to keep
correct, so they are tested directly rather than only through the two call
sites that use them.
"""

import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.audit import AuditAction
from switch_core.db.models import TENANT_ZERO_ID, AuditEvent
from switch_core.keys import UndecryptableError
from switch_core.logging_context import log_context, structured_fields
from switch_core.observability.catalogue import TRUST_CHECK_FAILURES
from switch_core.observability.metrics import MetricsRegistry, install, uninstall
from switch_core.security_events import LOGGER_NAME as SECURITY_LOGGER_NAME
from switch_core.trust.client import (
    _MAX_REDACTION_FINDINGS,
    TRUST_MESSAGE_TEXT_LIMIT,
    CheckedAgent,
    DynamicTrustClient,
    GuardrailBlockedError,
    GuardrailsCheckError,
    GuardrailsRefusedError,
    HttpTrustClient,
    NullTrustClient,
    TrustCheckResult,
    TrustDeletionError,
    TrustFinding,
    check_message,
    trust_annotation,
    trust_is_active,
)
from switch_core.trust.identity import TrustAgent, agent_fingerprint


@dataclass
class _FakeRow:
    endpoint: str
    policy_id: str
    api_key_encrypted: str


class _FakeStore:
    """Workspace `tenant-1` in organization `org-1`, which holds `row`, unless
    a test arranges others."""

    def __init__(self, row: _FakeRow | None) -> None:
        self.organizations: dict[str, str | None] = {"tenant-1": "org-1"}
        self.rows: dict[str, _FakeRow | None] = {"org-1": row}
        self.reads = 0
        self.lookups = 0
        # Run as a read happens, for a change that lands while it is made.
        self.during_read: Callable[[], None] | None = None
        self.fail_next = False

    @property
    def row(self) -> _FakeRow | None:
        return self.rows["org-1"]

    @row.setter
    def row(self, row: _FakeRow | None) -> None:
        self.rows["org-1"] = row

    async def organization_of(self, session: object, tenant_id: str) -> str | None:
        self.lookups += 1
        return self.organizations[tenant_id]

    async def get(self, session: object, organization_id: str) -> _FakeRow | None:
        self.reads += 1
        if self.during_read is not None:
            self.during_read()
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("the pool timed out")
        return self.rows.get(organization_id)


class _FakeSession:
    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSessionFactory:
    def __call__(self) -> _FakeSession:
        return _FakeSession()


class _FakeKeyring:
    def decrypt(self, value: str) -> str:
        return value.removeprefix("enc:")


class _UndecryptableKeyring:
    def decrypt(self, value: str) -> str:
        raise UndecryptableError("no key in the keyring opens this value")


def _dynamic_client(
    row: _FakeRow | None, handler, keyring=None, store=None, **kwargs
) -> DynamicTrustClient:
    return DynamicTrustClient(
        session_factory=_FakeSessionFactory(),  # type: ignore[arg-type]
        store=store or _FakeStore(row),  # type: ignore[arg-type]
        keyring=keyring or _FakeKeyring(),  # type: ignore[arg-type]
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        timeout_seconds=1.0,
        server_id="srv-1",
        **kwargs,
    )


async def _check(client: DynamicTrustClient, tenant_id: str = "tenant-1"):
    return await client.check(
        tenant_id=tenant_id,
        role="user",
        content="hi",
        room_id="room-1",
        agent=None,
    )


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise AssertionError("no request should be made")


@pytest.mark.asyncio
async def test_dynamic_client_behaves_like_null_with_no_row() -> None:
    client = _dynamic_client(None, _unreachable)
    result = await _check(client)
    assert result.outcome == "ok"


@pytest.mark.asyncio
async def test_dynamic_client_checks_against_the_current_row() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["key"] = request.headers.get("x-flintai-api-key")
        seen["policy"] = request.headers.get("x-guardrails-policy-id")
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"outcome": "GUARDRAIL_RESULT_OUTCOME_OK"})

    row = _FakeRow(
        endpoint="https://trust.example",
        policy_id="pol_123",
        api_key_encrypted="enc:k",
    )
    client = _dynamic_client(row, handler)
    result = await _check(client)

    assert seen["key"] == "k"
    assert seen["policy"] == "pol_123"
    assert seen["url"] == "https://trust.example/guardrails/check"
    assert result.outcome == "ok"


@pytest.mark.asyncio
async def test_a_workspace_in_no_organization_is_not_checked_and_asked_about_once() -> (
    None
):
    store = _FakeStore(None)
    store.organizations["tenant-orphan"] = None
    client = _dynamic_client(None, _unreachable, store=store)

    for _ in range(2):
        result = await _check(client, "tenant-orphan")

    assert (result.outcome, store.lookups, store.reads) == ("ok", 1, 0)


@pytest.mark.asyncio
async def test_dynamic_client_turns_an_undecryptable_key_into_a_check_error(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """A key encrypted under a key since dropped from SECRET_KEYS must not
    crash message sending — `check_message` only fails open on
    `GuardrailsCheckError`, so the decrypt failure has to become one."""
    row = _FakeRow(
        endpoint="https://trust.example",
        policy_id="pol_123",
        api_key_encrypted="enc:k",
    )
    client = _dynamic_client(row, _unreachable, keyring=_UndecryptableKeyring())

    with pytest.raises(GuardrailsCheckError):
        await _check(client)

    result = await check_message(
        client,
        session_factory,
        tenant_id="tenant-1",
        role="user",
        content="hi",
        room_id="room-1",
        agent=None,
    )
    assert result.outcome == "errored"


def _client(handler) -> HttpTrustClient:
    return HttpTrustClient(
        base_url="https://trust.example",
        api_key="k",
        policy_id="pol_123",
        timeout_seconds=1.0,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"outcome": "GUARDRAIL_RESULT_OUTCOME_OK"})


_ROW = _FakeRow(
    endpoint="https://trust.example", policy_id="pol_123", api_key_encrypted="enc:k"
)


@pytest.mark.asyncio
async def test_dynamic_client_reads_the_settings_once_for_many_checks() -> None:
    """Every message an agent sends is checked; the row hardly ever changes."""
    store = _FakeStore(_ROW)
    client = _dynamic_client(None, _ok, store=store)

    for _ in range(3):
        await _check(client)

    assert (store.lookups, store.reads) == (1, 1)


@pytest.mark.asyncio
async def test_settings_forgotten_are_read_before_the_next_check() -> None:
    """A change made through the gateway takes effect on the next message."""
    policies: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        policies.append(request.headers.get("x-guardrails-policy-id"))
        return _ok(request)

    store = _FakeStore(None)
    client = _dynamic_client(None, handler, store=store)
    await _check(client)
    store.row = _ROW

    client.forget("org-1")
    await _check(client)

    assert (policies, store.reads) == (["pol_123"], 2)


@pytest.mark.asyncio
async def test_forgetting_another_organizations_settings_keeps_these() -> None:
    store = _FakeStore(_ROW)
    client = _dynamic_client(None, _ok, store=store)
    await _check(client)

    client.forget("org-2")
    await _check(client)

    assert store.reads == 1


@pytest.mark.asyncio
async def test_forgetting_every_organizations_settings_reads_them_again() -> None:
    """As after this process may have missed a change."""
    store = _FakeStore(_ROW)
    client = _dynamic_client(None, _ok, store=store)
    await _check(client)

    client.forget_all()
    await _check(client)

    assert (store.lookups, store.reads) == (1, 2)


@pytest.mark.asyncio
async def test_settings_read_while_they_changed_are_not_kept() -> None:
    """The read may have seen the row from before the change."""
    store = _FakeStore(_ROW)
    client = _dynamic_client(None, _ok, store=store)
    store.during_read = lambda: client.forget("org-1")
    await _check(client)
    store.during_read = None

    await _check(client)

    assert store.reads == 2


@pytest.mark.asyncio
async def test_settings_read_while_everything_was_forgotten_are_not_kept() -> None:
    store = _FakeStore(_ROW)
    client = _dynamic_client(None, _ok, store=store)
    store.during_read = client.forget_all
    await _check(client)
    store.during_read = None

    await _check(client)

    assert store.reads == 2


@pytest.mark.asyncio
async def test_settings_older_than_the_most_kept_are_read_again() -> None:
    """For a change whose signal was lost."""
    store = _FakeStore(_ROW)
    client = _dynamic_client(None, _ok, store=store, max_age_seconds=0.0)

    await _check(client)
    await _check(client)

    assert store.reads == 2


@pytest.mark.asyncio
async def test_a_failed_read_is_read_again_by_the_next_check() -> None:
    store = _FakeStore(_ROW)
    client = _dynamic_client(None, _ok, store=store)
    store.fail_next = True
    with pytest.raises(GuardrailsCheckError):
        await _check(client)

    result = await _check(client)

    assert (result.outcome, store.reads) == ("ok", 2)


@pytest.mark.asyncio
async def test_posts_the_one_message_with_the_expected_headers():
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["policy"] = request.headers.get("x-guardrails-policy-id")
        seen["key"] = request.headers.get("x-flintai-api-key")
        seen["agent_name"] = request.headers.get("x-agent-name")
        seen["session_id"] = request.headers.get("x-agent-session-id")
        seen["turn_id"] = request.headers.get("x-agent-turn-id")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"outcome": "GUARDRAIL_RESULT_OUTCOME_OK"})

    client = _client(handler)
    result = await client.check(role="user", content="hi", room_id="room-1", agent=None)

    assert seen["url"] == "https://trust.example/guardrails/check"
    assert seen["policy"] == "pol_123"
    assert seen["key"] == "k"
    # A message no agent wrote carries the one shared identity; the room and
    # a fresh per-check id carry the per-call distinction.
    assert seen["agent_name"] == "Switch Rooms Agents"
    assert seen["session_id"] == "room-1"
    assert uuid.UUID(str(seen["turn_id"]))  # a fresh, well-formed UUID
    assert seen["body"] == {"messages": [{"role": "user", "content": "hi"}]}
    assert result.blocked is False


@pytest.mark.asyncio
async def test_an_agents_message_carries_the_agents_own_identity():
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["agent_id"] = request.headers.get("x-agent-id")
        seen["agent_name"] = request.headers.get("x-agent-name")
        return httpx.Response(200, json={"outcome": "GUARDRAIL_RESULT_OUTCOME_OK"})

    await _dynamic_client(_ROW, handler).check(
        tenant_id="tenant-1",
        role="assistant",
        content="hi",
        room_id="room-1",
        agent=TrustAgent(agent_id="a1", label="Reviewer"),
    )

    # The fingerprint the agent inventory names the agent by, in the
    # workspace the check is made in.
    assert seen["agent_id"] == agent_fingerprint("srv-1", "tenant-1", "a1")
    assert seen["agent_name"] == "Reviewer"


@pytest.mark.asyncio
async def test_a_name_beyond_ascii_goes_out_as_utf8():
    raw: dict[str, bytes] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        raw["agent_name"] = dict(request.headers.raw)[b"x-agent-name"]
        return httpx.Response(200, json={"outcome": "GUARDRAIL_RESULT_OUTCOME_OK"})

    await _client(handler).check(
        role="assistant",
        content="hi",
        room_id="room-1",
        agent=CheckedAgent(agent_id="agn_1", name="Café 🤖\r\nbot"),
    )

    assert raw["agent_name"] == "Café 🤖bot".encode()


@pytest.mark.asyncio
async def test_a_message_no_agent_wrote_carries_no_agent_id():
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["agent_id"] = request.headers.get("x-agent-id")
        return httpx.Response(200, json={"outcome": "GUARDRAIL_RESULT_OUTCOME_OK"})

    await _client(handler).check(
        role="user", content="hi", room_id="room-1", agent=None
    )

    assert seen["agent_id"] is None


@pytest.mark.asyncio
async def test_each_check_gets_its_own_turn_id():
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-agent-turn-id"))
        return httpx.Response(200, json={"outcome": "GUARDRAIL_RESULT_OUTCOME_OK"})

    client = _client(handler)
    await client.check(role="user", content="hi", room_id="room-1", agent=None)
    await client.check(role="user", content="hi", room_id="room-1", agent=None)

    assert len(seen) == 2
    assert seen[0] != seen[1]


@pytest.mark.asyncio
async def test_a_trailing_slash_on_the_base_url_does_not_double_up():
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"outcome": "GUARDRAIL_RESULT_OUTCOME_OK"})

    client = HttpTrustClient(
        base_url="https://trust.example/",
        api_key="k",
        policy_id="pol_123",
        timeout_seconds=1.0,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    await client.check(role="user", content="hi", room_id="room-1", agent=None)
    assert seen["url"] == "https://trust.example/guardrails/check"


@pytest.mark.asyncio
async def test_a_blocked_outcome_carries_its_findings():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "outcome": "GUARDRAIL_RESULT_OUTCOME_BLOCKED",
                "policy_id": "pol_123",
                "policy_name": "Default Policy",
                "findings": [
                    {
                        "category": "pii/email",
                        "detector_name": "PiiDetector",
                        "detected_string": "user@example.com",
                        "severity": "high",
                    }
                ],
            },
        )

    client = _client(handler)
    result = await client.check(
        role="user",
        content="my email is user@example.com",
        room_id="room-1",
        agent=None,
    )

    assert result.blocked is True
    assert result.policy_name == "Default Policy"
    finding = result.findings[0]
    assert finding.category == "pii/email"
    assert finding.severity == "high"
    # The raw detected text never travels past the wire client.
    assert not hasattr(finding, "detected_string")


@pytest.mark.asyncio
async def test_an_error_response_raises_rather_than_allowing_silently():
    client = _client(lambda request: httpx.Response(503, text="unavailable"))
    with pytest.raises(GuardrailsCheckError, match="503"):
        await client.check(role="user", content="hi", room_id="room-1", agent=None)


@pytest.mark.asyncio
async def test_a_network_failure_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    client = _client(handler)
    with pytest.raises(GuardrailsCheckError, match="failed"):
        await client.check(role="user", content="hi", room_id="room-1", agent=None)


@pytest.mark.asyncio
async def test_null_client_always_allows():
    result = await NullTrustClient().check(
        tenant_id="tenant-1",
        role="user",
        content="anything",
        room_id="room-1",
        agent=None,
    )
    assert result.blocked is False


@pytest.mark.asyncio
async def test_check_message_fails_open_on_error(
    session_factory: async_sessionmaker[AsyncSession],
):
    client = _dynamic_client(_ROW, lambda request: httpx.Response(500, text="boom"))
    result = await check_message(
        client,
        session_factory,
        tenant_id="tenant-1",
        role="user",
        content="hi",
        room_id="room-1",
        agent=None,
    )
    assert result == TrustCheckResult(
        outcome="errored", policy_id=None, policy_name=None
    )


@pytest.mark.asyncio
async def test_check_message_passes_through_a_block(
    session_factory: async_sessionmaker[AsyncSession],
):
    client = _dynamic_client(
        _ROW,
        lambda request: httpx.Response(
            200, json={"outcome": "GUARDRAIL_RESULT_OUTCOME_BLOCKED"}
        ),
    )
    result = await check_message(
        client,
        session_factory,
        tenant_id="tenant-1",
        role="assistant",
        content="hi",
        room_id="room-1",
        agent=None,
    )
    assert result.blocked is True


class _Verdict:
    def __init__(self, result: TrustCheckResult) -> None:
        self._result = result

    async def check(
        self,
        *,
        tenant_id: str,
        role: str,
        content: str,
        room_id: str,
        agent: TrustAgent | None,
    ) -> TrustCheckResult:
        return self._result

    async def is_active(self, tenant_id: str) -> bool:
        return True


def _security_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == SECURITY_LOGGER_NAME]


def _verdict(outcome: str) -> _Verdict:
    return _Verdict(
        TrustCheckResult(
            outcome=outcome,  # type: ignore[arg-type]
            policy_id="policy-1",
            policy_name="No secrets",
            findings=(TrustFinding("secret", "aws_key", "high"),),
            redacted_content="my key is [REDACTED]" if outcome == "redacted" else None,
        )
    )


async def _check_verdict(
    client: _Verdict, sessions: async_sessionmaker[AsyncSession]
) -> TrustCheckResult:
    with log_context(user_id="user-1", agent_id="agent-1"):
        return await check_message(
            client,  # type: ignore[arg-type]
            sessions,
            tenant_id=TENANT_ZERO_ID,
            role="assistant",
            content="my key is AKIAEXAMPLE",
            room_id="room-1",
            agent=None,
        )


async def _verdict_rows(
    sessions: async_sessionmaker[AsyncSession],
) -> list[AuditEvent]:
    async with sessions() as session:
        return list((await session.execute(select(AuditEvent))).scalars().all())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "action"),
    [
        ("blocked", AuditAction.TRUST_MESSAGE_BLOCKED),
        ("redacted", AuditAction.TRUST_MESSAGE_REDACTED),
    ],
)
async def test_a_block_or_redaction_is_an_audit_row_without_the_text(
    session_factory: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
    outcome: str,
    action: AuditAction,
) -> None:
    caplog.set_level(logging.INFO, logger=SECURITY_LOGGER_NAME)

    await _check_verdict(_verdict(outcome), session_factory)

    [row] = await _verdict_rows(session_factory)
    assert row.action == action
    assert row.tenant_id == TENANT_ZERO_ID
    assert row.actor_user_id == "user-1"
    assert (row.target_type, row.target_id) == ("room", "room-1")
    assert row.details == {
        "outcome": outcome,
        "policy_id": "policy-1",
        "policy_name": "No secrets",
        "role": "assistant",
        "findings": [
            {"category": "secret", "detector_name": "aws_key", "severity": "high"}
        ],
        "agent_id": "agent-1",
    }
    [record] = _security_records(caplog)
    fields = structured_fields(record)
    assert fields["switch"]["event"] == f"security.{action.value}"
    assert fields["switch"]["agent_id"] == "agent-1"
    assert fields["switch"]["room_id"] == "room-1"
    for text in ("AKIAEXAMPLE", "REDACTED"):
        assert text not in json.dumps(fields)
        assert text not in json.dumps(row.details)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["alerted", "errored"])
async def test_an_alert_or_error_is_written_to_the_log_only(
    session_factory: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
    outcome: str,
) -> None:
    caplog.set_level(logging.INFO, logger=SECURITY_LOGGER_NAME)

    await _check_verdict(_verdict(outcome), session_factory)

    assert await _verdict_rows(session_factory) == []
    [record] = _security_records(caplog)
    fields = structured_fields(record)
    assert fields["switch"]["event"] == "security.trust.verdict"
    assert fields["switch"]["scope"] == "log"
    assert fields["security_details"]["outcome"] == outcome
    assert "AKIAEXAMPLE" not in json.dumps(fields)


class _BrokenSessions:
    def __call__(self) -> AsyncSession:
        raise ConnectionRefusedError("database unreachable")


@pytest.mark.asyncio
async def test_a_block_that_cannot_be_recorded_is_raised_not_passed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The verdict never reaches the caller, so nothing it would have done
    with it, delivering included, happens."""
    with pytest.raises(ConnectionRefusedError):
        await _check_verdict(_verdict("blocked"), _BrokenSessions())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_an_ok_verdict_is_not_a_security_event(
    session_factory: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=SECURITY_LOGGER_NAME)
    client = _Verdict(TrustCheckResult(outcome="ok", policy_id="p", policy_name="n"))
    await check_message(
        client,  # type: ignore[arg-type]
        session_factory,
        tenant_id="tenant-1",
        role="user",
        content="hi",
        room_id="room-1",
        agent=None,
    )
    assert _security_records(caplog) == []


@pytest.mark.asyncio
async def test_an_error_status_is_told_apart_from_no_answer():
    """So connecting a policy can say Switch Trust refused it rather than
    couldn't be reached (`gateway/organization_guardrails.py`)."""
    client = _client(lambda request: httpx.Response(401, text="bad key"))
    with pytest.raises(GuardrailsRefusedError) as raised:
        await client.check(role="user", content="hi", room_id="room-1", agent=None)
    assert raised.value.status_code == 401


def test_guardrail_blocked_error_names_the_categories():
    result = TrustCheckResult(
        outcome="blocked",
        policy_id="pol_123",
        policy_name="Default",
        findings=(
            TrustFinding(
                category="pii/email", detector_name="PiiDetector", severity="high"
            ),
        ),
    )
    assert "pii/email" in str(GuardrailBlockedError(result))


@pytest.mark.asyncio
async def test_a_redacted_outcome_swaps_the_detected_text():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "outcome": "GUARDRAIL_RESULT_OUTCOME_REDACTED",
                "findings": [
                    {
                        "category": "pii/email",
                        "detector_name": "PiiDetector",
                        "detected_string": "user@example.com",
                        "severity": "high",
                    }
                ],
            },
        )

    client = _client(handler)
    result = await client.check(
        role="user",
        content="email me at user@example.com please",
        room_id="room-1",
        agent=None,
    )

    assert result.outcome == "redacted"
    assert result.redacted_content == "email me at [redacted] please"
    # Same guarantee as the blocked path: the raw text isn't exposed on the finding.
    assert not hasattr(result.findings[0], "detected_string")


@pytest.mark.asyncio
async def test_overlapping_detections_are_redacted_as_one():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "outcome": "GUARDRAIL_RESULT_OUTCOME_REDACTED",
                "findings": [
                    {
                        "category": "pii/name",
                        "detector_name": "PiiDetector",
                        "detected_string": "abcd",
                    },
                    {
                        "category": "pii/name",
                        "detector_name": "PiiDetector",
                        "detected_string": "cdefg",
                    },
                ],
            },
        )

    client = _client(handler)
    result = await client.check(
        role="user", content="abcdefg", room_id="room-1", agent=None
    )

    assert result.outcome == "redacted"
    assert result.redacted_content == "[redacted]"


@pytest.mark.asyncio
async def test_overlapping_occurrences_of_one_detection_are_redacted():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "outcome": "GUARDRAIL_RESULT_OUTCOME_REDACTED",
                "findings": [
                    {
                        "category": "pii/name",
                        "detector_name": "PiiDetector",
                        "detected_string": "aba",
                    }
                ],
            },
        )

    client = _client(handler)
    result = await client.check(
        role="user", content="ababa", room_id="room-1", agent=None
    )

    assert result.outcome == "redacted"
    assert result.redacted_content == "[redacted]"


@pytest.mark.asyncio
async def test_a_redacted_outcome_with_no_detected_text_is_blocked():
    client = _client(
        lambda request: httpx.Response(
            200, json={"outcome": "GUARDRAIL_RESULT_OUTCOME_REDACTED", "findings": []}
        )
    )
    result = await client.check(
        role="user", content="hello", room_id="room-1", agent=None
    )
    assert result.blocked
    assert result.redacted_content is None


@pytest.mark.asyncio
async def test_a_redaction_whose_detected_text_is_not_in_the_message_is_blocked():
    client = _client(
        lambda request: httpx.Response(
            200,
            json={
                "outcome": "GUARDRAIL_RESULT_OUTCOME_REDACTED",
                "findings": [
                    {
                        "category": "pii/email",
                        "detector_name": "PiiDetector",
                        "detected_string": "user@example.com",
                    },
                    {
                        "category": "secret/key",
                        "detector_name": "SecretDetector",
                        "detected_string": "sk-not-in-the-message",
                    },
                ],
            },
        )
    )
    result = await client.check(
        role="user",
        content="email me at user@example.com",
        room_id="room-1",
        agent=None,
    )
    assert result.blocked
    assert result.redacted_content is None


@pytest.mark.asyncio
async def test_an_alerted_outcome_is_not_blocked():
    client = _client(
        lambda request: httpx.Response(
            200,
            json={
                "outcome": "GUARDRAIL_RESULT_OUTCOME_ALERTED",
                "findings": [{"category": "pii/email", "detector_name": "PiiDetector"}],
            },
        )
    )
    result = await client.check(role="user", content="hi", room_id="room-1", agent=None)
    assert result.outcome == "alerted"
    assert result.blocked is False
    assert result.redacted_content is None


@pytest.mark.asyncio
async def test_an_unrecognised_outcome_is_treated_as_errored_not_allowed_silently():
    client = _client(
        lambda request: httpx.Response(200, json={"outcome": "SOMETHING_NEW"})
    )
    result = await client.check(role="user", content="hi", room_id="room-1", agent=None)
    assert result.outcome == "errored"


def test_trust_annotation_names_the_categories_for_an_alert():
    result = TrustCheckResult(
        outcome="alerted",
        policy_id=None,
        policy_name=None,
        findings=(
            TrustFinding(
                category="pii/email", detector_name="PiiDetector", severity=None
            ),
        ),
    )
    annotation = trust_annotation(result)
    assert annotation is not None
    assert "pii/email" in annotation


def test_trust_annotation_covers_errored_the_same_way_as_degraded():
    errored = TrustCheckResult(outcome="errored", policy_id=None, policy_name=None)
    assert trust_annotation(errored) is not None


def _posted_contents(handler_result: dict) -> tuple[list[str], Callable]:
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content)["messages"][0]["content"])
        return httpx.Response(200, json=handler_result)

    return posted, handler


@pytest.mark.asyncio
async def test_a_long_message_is_cut_before_the_check_and_says_so(
    session_factory: async_sessionmaker[AsyncSession],
):
    """A message padded past the cap cannot push its check into a timeout:
    only its start is sent, and the result says the rest went unchecked."""
    posted, handler = _posted_contents({"outcome": "GUARDRAIL_RESULT_OUTCOME_OK"})
    content = "a" * TRUST_MESSAGE_TEXT_LIMIT + "b" * 100_000

    result = await check_message(
        _dynamic_client(_ROW, handler),
        session_factory,
        tenant_id="tenant-1",
        role="user",
        content=content,
        room_id="room-1",
        agent=None,
    )

    assert posted == ["a" * TRUST_MESSAGE_TEXT_LIMIT]
    assert result.outcome == "ok"
    assert result.checked_part == "the first 20,000 characters"
    annotation = trust_annotation(result)
    assert annotation is not None
    assert "checked only the first 20,000 characters" in annotation


@pytest.mark.asyncio
async def test_a_message_within_the_cap_is_checked_whole_with_no_note(
    session_factory: async_sessionmaker[AsyncSession],
):
    posted, handler = _posted_contents({"outcome": "GUARDRAIL_RESULT_OUTCOME_OK"})
    content = "a" * TRUST_MESSAGE_TEXT_LIMIT

    result = await check_message(
        _dynamic_client(_ROW, handler),
        session_factory,
        tenant_id="tenant-1",
        role="user",
        content=content,
        room_id="room-1",
        agent=None,
    )

    assert posted == [content]
    assert result.checked_part is None
    assert trust_annotation(result) is None


@pytest.mark.asyncio
async def test_redacting_a_cut_message_keeps_its_unchecked_rest(
    session_factory: async_sessionmaker[AsyncSession],
):
    _, handler = _posted_contents(
        {
            "outcome": "GUARDRAIL_RESULT_OUTCOME_REDACTED",
            "findings": [
                {
                    "category": "pii/email",
                    "detector_name": "PiiDetector",
                    "detected_string": "user@example.com",
                }
            ],
        }
    )
    head = "user@example.com " + "a" * (TRUST_MESSAGE_TEXT_LIMIT - 17)

    result = await check_message(
        _dynamic_client(_ROW, handler),
        session_factory,
        tenant_id="tenant-1",
        role="user",
        content=head + "the rest",
        room_id="room-1",
        agent=None,
    )

    assert result.redacted_content == "[redacted] " + head[17:] + "the rest"
    assert result.checked_part is not None


def test_a_flag_on_a_message_checked_in_part_says_both():
    annotation = trust_annotation(
        TrustCheckResult(
            outcome="alerted",
            policy_id=None,
            policy_name=None,
            findings=(TrustFinding("pii/email", "PiiDetector", None),),
            checked_part="the first 20,000 characters",
        )
    )
    assert annotation is not None
    assert "flagged" in annotation
    assert "checked only the first 20,000 characters" in annotation


@pytest.mark.asyncio
async def test_a_timeout_is_counted_apart_from_other_failures(
    session_factory: async_sessionmaker[AsyncSession],
):
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    registry = MetricsRegistry()
    install(registry)
    try:
        for handler in (
            timeout,
            timeout,
            lambda request: httpx.Response(503, text="unavailable"),
            unreachable,
        ):
            result = await check_message(
                _dynamic_client(_ROW, handler),
                session_factory,
                tenant_id="tenant-1",
                role="user",
                content="hi",
                room_id="room-1",
                agent=None,
            )
            assert result.outcome == "errored"
        counted = {
            dict(point.attributes)["reason"]: point.value
            for payload in registry.collect()
            if payload.name == TRUST_CHECK_FAILURES.name
            for point in payload.numbers
        }
    finally:
        uninstall()
    assert counted == {"timeout": 2, "refused": 1, "error": 1}


def test_trust_annotation_is_none_for_ok_blocked_and_redacted():
    for outcome in ("ok", "blocked", "redacted"):
        result = TrustCheckResult(outcome=outcome, policy_id=None, policy_name=None)
        assert trust_annotation(result) is None


@pytest.mark.asyncio
async def test_is_active_follows_the_organizations_settings() -> None:
    complete = _FakeRow(
        endpoint="https://trust.example", policy_id="pol_1", api_key_encrypted="enc:k"
    )
    assert await _dynamic_client(complete, _unreachable).is_active("tenant-1") is True
    assert await _dynamic_client(None, _unreachable).is_active("tenant-1") is False
    assert await NullTrustClient().is_active("tenant-1") is False


class _UnreadableSettingsClient:
    async def is_active(self, tenant_id: str) -> bool:
        raise GuardrailsCheckError("database unavailable")

    async def check(
        self,
        *,
        tenant_id: str,
        role: str,
        content: str,
        room_id: str,
        agent: TrustAgent | None,
    ) -> TrustCheckResult:
        raise AssertionError("not called")


@pytest.mark.asyncio
async def test_trust_is_active_checks_anyway_when_settings_cannot_be_read() -> None:
    # Failing towards checking: each check then fails open with its visible
    # "could not check" note, instead of the message skipping Switch Trust.
    assert await trust_is_active(_UnreadableSettingsClient(), "tenant-1") is True  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_deleting_a_session_sends_the_room_id_with_the_check_credentials():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    await _client(handler).delete_session("room/1")

    (request,) = seen
    assert request.method == "DELETE"
    assert str(request.url) == "https://trust.example/guardrails/sessions/room%2F1"
    assert request.headers["x-flintai-api-key"] == "k"
    assert request.headers["x-guardrails-policy-id"] == "pol_123"
    assert request.headers["x-agent-session-id"] == "room/1"


@pytest.mark.asyncio
async def test_a_session_trust_never_held_counts_as_deleted():
    await _client(lambda request: httpx.Response(404)).delete_session("room-1")


@pytest.mark.asyncio
async def test_a_refused_deletion_raises():
    with pytest.raises(TrustDeletionError, match="500"):
        await _client(lambda request: httpx.Response(500, text="down")).delete_session(
            "room-1"
        )


@pytest.mark.asyncio
async def test_an_unreachable_deletion_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(TrustDeletionError):
        await _client(handler).delete_session("room-1")


@pytest.mark.asyncio
async def test_the_session_eraser_follows_the_purged_organizations_own_settings():
    store = _FakeStore(None)
    store.rows["org-2"] = _ROW
    client = _dynamic_client(None, _unreachable, store=store)
    assert await client.session_eraser("org-1") is None
    eraser = await client.session_eraser("org-2")
    assert isinstance(eraser, HttpTrustClient)


@pytest.mark.asyncio
async def test_unreadable_settings_give_no_session_eraser_but_an_error():
    store = _FakeStore(_ROW)
    store.fail_next = True
    with pytest.raises(GuardrailsCheckError):
        await _dynamic_client(None, _unreachable, store=store).session_eraser("org-1")


@pytest.mark.asyncio
async def test_bounded_work_regression_many_overlapping_detections():

    def handler(request: httpx.Request) -> httpx.Response:
        findings = [
            {
                "category": "pii/name",
                "detector_name": "PiiDetector",
                "detected_string": "a" * (10000 + k),
            }
            for k in range(10)
        ]
        return httpx.Response(
            200,
            json={
                "outcome": "GUARDRAIL_RESULT_OUTCOME_REDACTED",
                "findings": findings,
            },
        )

    client = _client(handler)
    content = "a" * 20000
    start = time.perf_counter()
    result = await client.check(
        role="user", content=content, room_id="room-1", agent=None
    )
    elapsed = time.perf_counter() - start

    assert result.outcome == "redacted"
    assert result.redacted_content == "[redacted]"
    assert elapsed < 1.0


@pytest.mark.asyncio
async def test_over_cap_detections_are_blocked():

    def handler(request: httpx.Request) -> httpx.Response:
        findings = [
            {
                "category": "pii/name",
                "detector_name": "PiiDetector",
                "detected_string": f"string{k}",
            }
            for k in range(_MAX_REDACTION_FINDINGS + 1)
        ]
        return httpx.Response(
            200,
            json={
                "outcome": "GUARDRAIL_RESULT_OUTCOME_REDACTED",
                "findings": findings,
            },
        )

    client = _client(handler)
    content = "".join(f"string{k} " for k in range(_MAX_REDACTION_FINDINGS + 1))
    result = await client.check(
        role="user", content=content, room_id="room-1", agent=None
    )

    assert result.outcome == "blocked"
    assert result.redacted_content is None
