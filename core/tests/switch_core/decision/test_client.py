"""The decision client against stub decision services on real sockets: a
good answer, every way of not getting one, where each workspace's decisions
go, the Test button's classified errors, and what is reported to telemetry."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import TENANT_ZERO_ID, DecisionSettings, Tenant
from switch_core.db.stores.decision_settings_store import DecisionSettingsStore
from switch_core.decision.client import (
    MAX_MODEL_LABELS,
    ContextMessage,
    Decided,
    DecisionAgent,
    DecisionAnswer,
    DecisionAttachment,
    DecisionMessage,
    DecisionRequest,
    DecisionRoom,
    DynamicDecisionClient,
    Failed,
    Unavailable,
    confidence_bucket,
    decide_url,
)
from switch_core.decision.routing import RoutingMode
from switch_core.decision.settings import (
    NO_BACKEND_CLOUD_REASON,
    NO_BACKEND_REASON,
    UNKNOWN_CHOICE_REASON,
    WORKSPACE_OFF_REASON,
    DecisionAvailability,
    ServerDefault,
)
from switch_core.keys import Keyring
from switch_core.observability.catalogue import (
    DECISION_BACKEND_ERRORS,
    DECISION_CONFIDENCE,
    DECISION_DURATION,
    DECISION_FAILURES,
    DECISION_MODEL_TIME,
    DECISION_REQUESTS,
)
from switch_core.outbound import OutboundPolicy, guarded_async_client
from switch_core.telemetry.catalogue import validate
from tests.conftest import TEST_KEYRING
from tests.metric_readings import Readings, recording_metrics

_GOOD = {
    "agent": "deploy",
    "model_choice": "deploy",
    "confidence": 0.91,
    "threshold": 0.6,
    "reason": "the question is about a deploy",
    "model": "clef-flash",
    "latency_ms": 312,
}


@dataclass
class _Stub:
    """A decision service on 127.0.0.1 that answers every request with
    `status` and `body`, after `delay` seconds, and records what it was
    sent."""

    status: int = 200
    body: bytes = json.dumps(_GOOD).encode()
    delay: float = 0.0
    received: list[tuple[dict[str, str], dict[str, Any]]] = field(default_factory=list)
    url: str = ""

    async def handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        headers = {
            name.strip().lower(): value.strip()
            for name, _, value in (line.partition(":") for line in lines[1:] if line)
        }
        body = await reader.readexactly(int(headers.get("content-length", "0")))
        self.received.append((headers, json.loads(body)))
        await asyncio.sleep(self.delay)
        reason = {
            200: "OK",
            400: "Bad Request",
            401: "Unauthorized",
            500: "Internal Server Error",
            502: "Bad Gateway",
        }
        writer.write(
            f"HTTP/1.1 {self.status} {reason.get(self.status, 'Status')}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(self.body)}\r\n"
            "Connection: close\r\n\r\n".encode()
            + self.body
        )
        await writer.drain()
        writer.close()


@pytest.fixture
async def stub() -> AsyncIterator[_Stub]:
    service = _Stub()
    server = await asyncio.start_server(service.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    service.url = f"http://127.0.0.1:{port}/decide"
    async with server:
        yield service
        server.close()


@pytest.fixture
async def other() -> AsyncIterator[_Stub]:
    """A second decision service: a workspace's own endpoint."""
    service = _Stub()
    server = await asyncio.start_server(service.handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    service.url = f"http://127.0.0.1:{port}/decide"
    async with server:
        yield service
        server.close()


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


class _Telemetry:
    """Records what is reported, after checking it against the catalogue, as
    the real service does."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def emit(self, event: str, **properties: Any) -> None:
        validate(event, properties)
        self.events.append((event, properties))


TENANT_B = "decision-client-tenant-b"


def _client(
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    url: str | None,
    *,
    api_key: str | None = None,
    endpoint_allowed: bool = True,
    enabled: bool = True,
    telemetry: _Telemetry | None = None,
    cache_seconds: float = 0,
    keyring: Keyring = TEST_KEYRING,
    allowed: str = "127.0.0.1",
) -> DynamicDecisionClient:
    return DynamicDecisionClient(
        session_factory=session_factory,
        availability=DecisionAvailability(
            enabled=enabled,
            server=ServerDefault(
                endpoint_url=url, api_key=api_key, endpoint_allowed=endpoint_allowed
            ),
            store=DecisionSettingsStore(),
            default_routing=RoutingMode.FOLLOW_UPS,
        ),
        keyring=keyring,
        client=http,
        guarded_client=guarded_async_client(OutboundPolicy.parse(allowed)),
        outbound_policy=OutboundPolicy.parse(allowed),
        timeout_seconds=0.5,
        telemetry=telemetry,  # type: ignore[arg-type]
        cache_seconds=cache_seconds,
    )


async def _save(
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: str,
    *,
    backend: str,
    endpoint: str | None = None,
    api_key: str | None = None,
    threshold: float | None = None,
) -> None:
    async with session_factory() as session:
        await DecisionSettingsStore().save(
            session,
            tenant_id,
            backend=backend,
            endpoint=endpoint,
            api_key_encrypted=TEST_KEYRING.encrypt(api_key) if api_key else None,
            threshold=threshold,
        )
        await session.commit()


async def _tenant_b(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        session.add(Tenant(id=TENANT_B, slug=TENANT_B, name=TENANT_B))
        await session.commit()


def _request() -> DecisionRequest:
    return DecisionRequest(
        room=DecisionRoom(name="ops", instructions="Keep it short."),
        message=DecisionMessage(
            sender="alice",
            text="can someone check why last night's deploy failed?",
            thread_id=None,
        ),
        agents=[
            DecisionAgent(name="deploy", description="Runs deploys", role=None),
            DecisionAgent(name="billing", description="Invoices", role="finance"),
        ],
        thread=[],
        recent=[
            ContextMessage(
                sender="alice",
                sender_kind="person",
                text="@deploy is the pipeline green?",
                addressed=["deploy"],
            ),
            ContextMessage(
                sender="deploy", sender_kind="agent", text="Yes", addressed=[]
            ),
        ],
    )


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


async def _decide(client: DynamicDecisionClient, tenant_id: str = TENANT_ZERO_ID):
    return await client.decide(
        _request(), tenant_id=tenant_id, room_id="room-1", decision_id="decision-1"
    )


class TestTheServerDefault:
    async def test_a_good_answer(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        outcome = await _decide(
            _client(session_factory, http, stub.url, api_key="placeholder")
        )

        assert isinstance(outcome, Decided)
        assert outcome.backend == "server_default"
        assert outcome.answer == DecisionAnswer(
            agent="deploy",
            model_choice="deploy",
            confidence=0.91,
            threshold=0.6,
            reason="the question is about a deploy",
            model="clef-flash",
            latency_ms=312.0,
        )
        [(headers, body)] = stub.received
        assert headers["authorization"] == "Bearer placeholder"
        assert "x-decision-backend" not in headers
        assert body == _request().model_dump(mode="json")
        assert "attachments" not in body["message"]
        assert "confidence_threshold" not in body

    async def test_attachments_are_sent_only_for_a_message_with_files(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        request = _request()
        request.message.attachments = [
            DecisionAttachment(name="screenshot.png", kind="image")
        ]
        request.recent[0].attachments = [
            DecisionAttachment(name="app.log", kind="file")
        ]

        await _client(session_factory, http, stub.url).decide(
            request, tenant_id=TENANT_ZERO_ID, room_id="room-1", decision_id="d-1"
        )

        [(_, body)] = stub.received
        assert body["message"]["attachments"] == [
            {"name": "screenshot.png", "kind": "image"}
        ]
        assert body["recent"][0]["attachments"] == [{"name": "app.log", "kind": "file"}]
        assert "attachments" not in body["recent"][1]
        assert body["thread"] == []

    async def test_no_key_sends_no_authorization(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        await _decide(_client(session_factory, http, stub.url))

        [(headers, _)] = stub.received
        assert "authorization" not in headers

    async def test_nobody_is_an_answer(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        stub.body = json.dumps(
            {**_GOOD, "agent": None, "model_choice": "billing", "confidence": 0.45}
        ).encode()

        outcome = await _decide(_client(session_factory, http, stub.url))

        assert isinstance(outcome, Decided)
        assert outcome.answer.agent is None
        assert outcome.answer.model_choice == "billing"

    async def test_no_server_default_and_no_choice_is_unavailable(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
    ) -> None:
        outcome = await _decide(_client(session_factory, http, None))

        assert isinstance(outcome, Unavailable)
        assert outcome.reason is not None
        assert "Message routing" in outcome.reason

    async def test_the_flag_off_is_unavailable(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        client = _client(session_factory, http, stub.url, enabled=False)

        assert isinstance(await _decide(client), Unavailable)
        async with session_factory() as session:
            assert not await client.available(session, TENANT_ZERO_ID)
        assert stub.received == []


class TestFailures:
    async def test_a_timeout(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        stub.delay = 2.0

        with caplog.at_level(logging.WARNING):
            outcome = await _decide(_client(session_factory, http, stub.url))

        assert isinstance(outcome, Failed) and outcome.reason == "timeout"
        assert "did not answer within 0.5s" in caplog.text
        assert "room-1" in caplog.text

    async def test_a_service_that_is_not_running(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        url = f"http://127.0.0.1:{_closed_port()}/decide"

        with caplog.at_level(logging.WARNING):
            outcome = await _decide(_client(session_factory, http, url))

        assert isinstance(outcome, Failed) and outcome.reason == "unreachable"
        assert "could not be reached" in caplog.text
        assert url in caplog.text

    @pytest.mark.parametrize("status", [500, 502, 401, 201])
    async def test_any_status_but_200(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
        caplog: pytest.LogCaptureFixture,
        status: int,
    ) -> None:
        stub.status = status
        stub.body = b'{"detail": "model server unreachable"}'

        with caplog.at_level(logging.WARNING):
            outcome = await _decide(_client(session_factory, http, stub.url))

        assert isinstance(outcome, Failed) and outcome.reason == "error_status"
        assert f"answered with status {status}" in caplog.text
        assert f"answered with status {status}" in outcome.message
        # The endpoint's own words are never echoed into the log.
        assert "model server unreachable" not in caplog.text
        assert "model server unreachable" not in outcome.message

    @pytest.mark.parametrize(
        "body",
        [
            b"not json",
            b"[]",
            json.dumps({k: v for k, v in _GOOD.items() if k != "agent"}).encode(),
            json.dumps({**_GOOD, "agent": 7}).encode(),
            json.dumps({**_GOOD, "confidence": "high"}).encode(),
            json.dumps({**_GOOD, "threshold": None}).encode(),
        ],
    )
    async def test_a_malformed_body(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
        caplog: pytest.LogCaptureFixture,
        body: bytes,
    ) -> None:
        stub.body = body

        with caplog.at_level(logging.WARNING):
            outcome = await _decide(_client(session_factory, http, stub.url))

        assert isinstance(outcome, Failed) and outcome.reason == "bad_answer"
        assert "answered something other than a decision" in caplog.text

    async def test_a_name_that_was_not_a_candidate(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        stub.body = json.dumps({**_GOOD, "agent": "docs"}).encode()

        with caplog.at_level(logging.WARNING):
            outcome = await _decide(_client(session_factory, http, stub.url))

        assert isinstance(outcome, Failed) and outcome.reason == "bad_answer"
        [record] = [
            r for r in caplog.records if "not one of the candidates" in r.message
        ]
        assert record.levelno == logging.ERROR
        assert "'docs'" in record.message

    async def test_a_key_the_server_cannot_decrypt(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        other: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        await _save(
            session_factory,
            TENANT_ZERO_ID,
            backend="endpoint",
            endpoint=other.url,
            api_key="lost-key",
        )
        rotated = Keyring.parse("other:" + "z" * 40, legacy_secret=None)

        outcome = await _decide(
            _client(session_factory, http, stub.url, keyring=rotated)
        )

        assert isinstance(outcome, Failed) and outcome.reason == "key_unreadable"
        assert other.received == [] and stub.received == []


class TestEachWorkspacesBackend:
    async def test_a_saved_endpoint_applies_to_its_workspace_only(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        other: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        await _tenant_b(session_factory)
        client = _client(session_factory, http, stub.url, api_key="server-key")
        await _decide(client, TENANT_ZERO_ID)
        await _decide(client, TENANT_B)
        assert len(stub.received) == 2

        await _save(
            session_factory,
            TENANT_ZERO_ID,
            backend="endpoint",
            endpoint=other.url,
            api_key="workspace-key",
            threshold=0.75,
        )
        outcome = await _decide(client, TENANT_ZERO_ID)
        await _decide(client, TENANT_B)

        assert isinstance(outcome, Decided) and outcome.backend == "endpoint"
        [(headers, body)] = other.received
        assert headers["authorization"] == "Bearer workspace-key"
        assert body["confidence_threshold"] == 0.75
        assert len(stub.received) == 3
        assert stub.received[-1][0]["authorization"] == "Bearer server-key"

    async def test_a_workspace_endpoint_is_not_used_where_the_server_forbids_it(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        other: _Stub,
        http: httpx.AsyncClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # Saved on a self-hosted server that later became Switch Cloud's.
        await _save(
            session_factory,
            TENANT_ZERO_ID,
            backend="endpoint",
            endpoint=other.url,
            api_key="workspace-key",
            threshold=0.75,
        )
        client = _client(
            session_factory,
            http,
            stub.url,
            api_key="server-key",
            endpoint_allowed=False,
        )

        with caplog.at_level(logging.WARNING):
            outcome = await _decide(client)

        assert isinstance(outcome, Decided) and outcome.backend == "server_default"
        assert other.received == []
        [(headers, body)] = stub.received
        assert headers["authorization"] == "Bearer server-key"
        assert body["confidence_threshold"] == 0.75
        assert "does not allow" in caplog.text

    async def test_the_server_default_with_a_threshold(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        await _save(
            session_factory, TENANT_ZERO_ID, backend="server_default", threshold=0.8
        )

        outcome = await _decide(_client(session_factory, http, stub.url))

        assert isinstance(outcome, Decided) and outcome.backend == "server_default"
        [(headers, body)] = stub.received
        assert body["confidence_threshold"] == 0.8
        assert "x-decision-backend" not in headers

    @pytest.mark.parametrize(
        "backend", ["haiku_anthropic", "haiku_bedrock", "self_hosted", "gemini"]
    )
    async def test_a_saved_model_choice_uses_the_server_default(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
        backend: str,
    ) -> None:
        # Saved by an older release, before the migration rewrote it: the
        # workspace's messages are decided by the operator's model, with no
        # backend named and no key of the workspace's sent.
        client = _client(session_factory, http, stub.url, api_key="server-key")

        async def older_row(session: AsyncSession, tenant_id: str) -> DecisionSettings:
            return DecisionSettings(
                tenant_id=tenant_id,
                backend=backend,
                api_key_encrypted=TEST_KEYRING.encrypt("fake-key-AwcA"),
                threshold=0.7,
            )

        monkeypatch.setattr(client.availability.store, "get", older_row)

        outcome = await _decide(client)

        assert isinstance(outcome, Decided) and outcome.backend == "server_default"
        [(headers, body)] = stub.received
        assert headers["authorization"] == "Bearer server-key"
        assert "x-decision-backend" not in headers
        assert "x-decision-anthropic-key" not in headers
        assert body["confidence_threshold"] == 0.7

    async def test_an_older_releases_none_keeps_auto_route_off(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client = _client(session_factory, http, stub.url)

        async def older_row(session: AsyncSession, tenant_id: str) -> DecisionSettings:
            return DecisionSettings(tenant_id=tenant_id, backend="none")

        monkeypatch.setattr(client.availability.store, "get", older_row)

        outcome = await _decide(client)

        assert isinstance(outcome, Unavailable)
        assert outcome.reason == WORKSPACE_OFF_REASON
        assert stub.received == []

    async def test_no_server_default_is_unavailable_with_the_reason(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        await _save(session_factory, TENANT_ZERO_ID, backend="server_default")

        outcome = await _decide(_client(session_factory, http, None))
        on_cloud = await _decide(
            _client(session_factory, http, None, endpoint_allowed=False)
        )

        assert isinstance(outcome, Unavailable)
        assert outcome.reason == NO_BACKEND_REASON
        assert isinstance(on_cloud, Unavailable)
        assert on_cloud.reason == NO_BACKEND_CLOUD_REASON
        assert stub.received == []

    async def test_a_choice_this_release_does_not_know_is_off_not_a_crash(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A newer release wrote it (a rolling deploy, or a rollback): nothing
        # is sent anywhere the workspace didn't choose, and it is logged. The
        # CHECK keeps such a value out of this schema, so the store hands it
        # over as the newer schema would.
        client = _client(session_factory, http, stub.url)

        async def newer_row(session: AsyncSession, tenant_id: str) -> DecisionSettings:
            return DecisionSettings(tenant_id=tenant_id, backend="from_the_future")

        monkeypatch.setattr(client.availability.store, "get", newer_row)

        with caplog.at_level(logging.WARNING):
            outcome = await _decide(client)

        assert isinstance(outcome, Unavailable)
        assert outcome.reason == UNKNOWN_CHOICE_REASON
        assert stub.received == []
        assert "'from_the_future'" in caplog.text

    async def test_a_cached_setting_is_dropped_on_forget(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        other: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        client = _client(session_factory, http, stub.url, cache_seconds=60)
        await _decide(client)
        await _save(
            session_factory, TENANT_ZERO_ID, backend="endpoint", endpoint=other.url
        )

        await _decide(client)
        assert other.received == []
        client.forget(TENANT_ZERO_ID)
        await _decide(client)
        assert len(other.received) == 1
        assert len(stub.received) == 2


class TestTelemetry:
    async def test_a_decision_reports_counts_and_timings_only(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        telemetry = _Telemetry()
        client = _client(session_factory, http, stub.url, telemetry=telemetry)

        await _decide(client)
        stub.body = json.dumps({**_GOOD, "agent": None, "confidence": None}).encode()
        await _decide(client)

        [(made, first), (_, second)] = telemetry.events
        assert made == "decision_made"
        assert set(first) == {
            "backend",
            "outcome",
            "confidence",
            "latency_ms",
            "fallback",
        }
        assert first["backend"] == "server_default"
        # The stub is an older service that says nothing about a fallback.
        assert first["fallback"] == "unknown"
        assert first["outcome"] == "agent"
        assert first["confidence"] == "0.9_1.0"
        assert isinstance(first["latency_ms"], int) and first["latency_ms"] >= 0
        assert second["outcome"] == "none" and second["confidence"] == "none"
        flat = json.dumps(telemetry.events)
        for identifier in ("room-1", "deploy", "alice", "ops", "pipeline"):
            assert identifier not in flat

    async def test_a_failure_reports_its_reason(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
    ) -> None:
        telemetry = _Telemetry()
        url = f"http://127.0.0.1:{_closed_port()}/decide"

        await _decide(_client(session_factory, http, url, telemetry=telemetry))

        assert telemetry.events == [
            ("decision_failed", {"backend": "server_default", "reason": "unreachable"})
        ]

    @pytest.mark.parametrize(
        ("confidence", "bucket"),
        [
            (None, "none"),
            (0.2, "lt_0.5"),
            (0.5, "0.5_0.6"),
            (0.65, "0.6_0.7"),
            (0.79, "0.7_0.8"),
            (0.8, "0.8_0.9"),
            (0.95, "0.9_1.0"),
            (1.0, "0.9_1.0"),
        ],
    )
    def test_confidence_buckets(self, confidence: float | None, bucket: str) -> None:
        assert confidence_bucket(confidence) == bucket


class TestTheTestButton:
    async def test_a_working_endpoint(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        other: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        other.body = json.dumps({**_GOOD, "agent": "deploy-bot"}).encode()

        outcome = await _client(session_factory, http, None).test(
            backend="endpoint", endpoint=other.url, api_key="k", threshold=0.5
        )

        assert outcome.ok and outcome.agent == "deploy-bot"
        assert outcome.confidence == 0.91
        assert outcome.latency_ms is not None
        [(headers, body)] = other.received
        assert headers["authorization"] == "Bearer k"
        assert body["confidence_threshold"] == 0.5
        assert {a["name"] for a in body["agents"]} == {
            "deploy-bot",
            "billing-bot",
            "docs-bot",
        }

    async def test_an_endpoint_that_does_not_answer(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
    ) -> None:
        outcome = await _client(session_factory, http, None).test(
            backend="endpoint",
            endpoint=f"http://127.0.0.1:{_closed_port()}/decide",
            api_key=None,
            threshold=None,
        )

        assert not outcome.ok and outcome.error_code == "unreachable"

    async def test_a_slow_endpoint(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        other: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        other.delay = 2.0

        outcome = await _client(session_factory, http, None).test(
            backend="endpoint", endpoint=other.url, api_key=None, threshold=None
        )

        assert outcome.error_code == "timeout"

    @pytest.mark.parametrize(
        ("backend", "status", "body", "code"),
        [
            ("endpoint", 401, b'{"detail": "bad token"}', "unauthorized"),
            (
                "default",
                400,
                b'{"detail": "no", "code": "backend_unavailable"}',
                "backend_unavailable",
            ),
            ("endpoint", 500, b'{"detail": "boom"}', "bad_answer"),
            ("endpoint", 200, b"[]", "bad_answer"),
        ],
    )
    async def test_classified_errors(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
        backend: str,
        status: int,
        body: bytes,
        code: str,
    ) -> None:
        stub.status, stub.body = status, body

        outcome = await _client(session_factory, http, stub.url).test(
            backend=backend,  # type: ignore[arg-type]
            endpoint=stub.url if backend == "endpoint" else None,
            api_key="fake-key",
            threshold=None,
        )

        assert not outcome.ok and outcome.error_code == code
        assert outcome.error_message
        assert body.decode() not in outcome.error_message
        if status != 200:
            assert f"status {status}" in outcome.error_message

    async def test_an_error_page_is_not_echoed_into_the_log_or_the_result(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        stub.status = 500
        stub.body = b"<html><body>internal-detail-Xq7 stack trace</body></html>"

        with caplog.at_level(logging.DEBUG):
            outcome = await _client(session_factory, http, None).test(
                backend="endpoint", endpoint=stub.url, api_key=None, threshold=None
            )

        assert outcome.error_code == "bad_answer"
        assert outcome.error_message is not None
        assert "status 500" in outcome.error_message
        assert "internal-detail-Xq7" not in outcome.error_message
        assert "internal-detail-Xq7" not in caplog.text

    async def test_the_server_default_with_the_servers_own_key(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        outcome = await _client(
            session_factory, http, stub.url, api_key="server-key"
        ).test(
            backend="default",
            endpoint=None,
            api_key="workspace-key",
            threshold=None,
        )
        missing = await _client(session_factory, http, None).test(
            backend="default", endpoint=None, api_key=None, threshold=None
        )

        assert outcome.ok and outcome.agent == "deploy"
        [(headers, _)] = stub.received
        assert headers["authorization"] == "Bearer server-key"
        assert "x-decision-backend" not in headers
        assert missing.error_code == "not_configured"


@pytest.mark.parametrize(
    ("url", "posted"),
    [
        ("http://decision.test", "http://decision.test/decide"),
        ("http://decision.test:8230/", "http://decision.test:8230/decide"),
        ("http://decision.test/decide", "http://decision.test/decide"),
        ("https://proxy.test/team/decide", "https://proxy.test/team/decide"),
    ],
)
def test_a_base_url_gets_the_decide_route(url: str, posted: str) -> None:
    assert decide_url(url) == posted


class TestTheOutboundPolicy:
    async def test_a_workspace_endpoint_it_refuses_is_a_failure_and_not_sent(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        other: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        await _save(
            session_factory, TENANT_ZERO_ID, backend="endpoint", endpoint=other.url
        )
        telemetry = _Telemetry()

        outcome = await _decide(
            _client(session_factory, http, stub.url, allowed="", telemetry=telemetry)
        )

        assert isinstance(outcome, Failed) and outcome.reason == "endpoint_refused"
        assert other.received == [] and stub.received == []
        assert telemetry.events == [
            ("decision_failed", {"backend": "endpoint", "reason": "endpoint_refused"})
        ]

    async def test_a_listed_private_endpoint_is_reached(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        other: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        await _save(
            session_factory, TENANT_ZERO_ID, backend="endpoint", endpoint=other.url
        )

        outcome = await _decide(
            _client(session_factory, http, stub.url, allowed="127.0.0.0/8")
        )

        assert isinstance(outcome, Decided) and outcome.backend == "endpoint"
        assert len(other.received) == 1

    async def test_the_server_default_is_not_checked(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        client = _client(session_factory, http, stub.url, allowed="")

        default = await _decide(client)

        assert isinstance(default, Decided) and default.backend == "server_default"
        assert len(stub.received) == 1

    async def test_the_test_button_says_refused(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        other: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        outcome = await _client(session_factory, http, None, allowed="").test(
            backend="endpoint", endpoint=other.url, api_key=None, threshold=None
        )

        assert outcome.error_code == "refused"
        assert outcome.error_message is not None
        assert "OUTBOUND_ALLOWED_PRIVATE_HOSTS" in outcome.error_message
        assert other.received == []


class TestMetrics:
    """What an operator's collector receives for each decision: counts by
    backend, model and outcome, failures by reason, and timings, with no room,
    agent or message in any attribute."""

    async def test_an_answer_with_an_agent(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        with recording_metrics() as registry:
            await _decide(_client(session_factory, http, stub.url))
            readings = Readings(registry)

        series = {"backend": "server_default", "model": "clef-flash"}
        assert readings.total(DECISION_REQUESTS.name, **series, outcome="agent") == 1
        assert readings.count(DECISION_DURATION.name, **series) == 1
        assert readings.count(DECISION_CONFIDENCE.name, **series) == 1
        assert readings.count(DECISION_MODEL_TIME.name, **series) == 1
        assert readings.total(DECISION_FAILURES.name) == 0
        assert readings.attribute_values() <= {
            "server_default",
            "clef-flash",
            "agent",
            "unknown",
        }

    @pytest.mark.parametrize(
        ("said", "fallback", "answered_by"),
        [
            (
                {"fallback": "won", "answered_by": "bedrock"},
                "won",
                "bedrock",
            ),
            (
                {"fallback": "not_needed", "answered_by": "bedrock_openai"},
                "not_needed",
                "bedrock_openai",
            ),
            (
                {"fallback": "primary_failed", "answered_by": "bedrock"},
                "primary_failed",
                "bedrock",
            ),
            ({"fallback": None, "answered_by": "systemone"}, "none", "systemone"),
            (
                {"fallback": "from_the_future", "answered_by": "a-new-backend"},
                "other",
                "other",
            ),
            ({}, "unknown", "unknown"),
        ],
    )
    async def test_the_fallback_and_who_answered_come_from_the_answer(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
        said: dict[str, object],
        fallback: str,
        answered_by: str,
    ) -> None:
        stub.body = json.dumps(
            {**_GOOD, **said, "prompt_tokens": 812, "output_tokens": 1}
        ).encode()

        with recording_metrics() as registry:
            outcome = await _decide(_client(session_factory, http, stub.url))
            readings = Readings(registry)

        assert isinstance(outcome, Decided)
        assert outcome.answer.prompt_tokens == 812
        assert outcome.answer.output_tokens == 1
        assert (
            readings.total(
                DECISION_REQUESTS.name,
                backend="server_default",
                outcome="agent",
                fallback=fallback,
                answered_by=answered_by,
            )
            == 1
        )

    async def test_a_failure_has_no_fallback_or_answerer(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        stub.status = 502
        stub.body = json.dumps(
            {"detail": "deadline", "error_kind": "model_server_timeout"}
        ).encode()

        with recording_metrics() as registry:
            await _decide(_client(session_factory, http, stub.url))
            readings = Readings(registry)

        assert (
            readings.total(
                DECISION_REQUESTS.name,
                outcome="failed",
                fallback="unknown",
                answered_by="unknown",
            )
            == 1
        )

    async def test_two_models_behind_the_server_default_are_told_apart(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        client = _client(session_factory, http, stub.url)

        with recording_metrics() as registry:
            stub.body = json.dumps({**_GOOD, "model": "strands-decider-E4B"}).encode()
            await _decide(client)
            stub.body = json.dumps(
                {**_GOOD, "agent": None, "model": "gemini-decision-1"}
            ).encode()
            await _decide(client)
            readings = Readings(registry)

        def requests(model: str, outcome: str) -> float:
            return readings.total(
                DECISION_REQUESTS.name,
                backend="server_default",
                model=model,
                outcome=outcome,
            )

        assert requests("strands-decider-E4B", "agent") == 1
        assert requests("gemini-decision-1", "none") == 1
        assert readings.total(DECISION_REQUESTS.name, backend="server_default") == 2
        for model in ("strands-decider-E4B", "gemini-decision-1"):
            assert readings.count(DECISION_CONFIDENCE.name, model=model) == 1

    async def test_a_workspace_endpoints_model_name_is_not_kept(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        other: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        await _save(
            session_factory, TENANT_ZERO_ID, backend="endpoint", endpoint=other.url
        )
        other.body = json.dumps({**_GOOD, "model": "acme-corp-private-1"}).encode()

        with recording_metrics() as registry:
            await _decide(_client(session_factory, http, stub.url))
            readings = Readings(registry)

        assert (
            readings.total(
                DECISION_REQUESTS.name,
                backend="endpoint",
                model="workspace_endpoint",
                outcome="agent",
            )
            == 1
        )
        assert "acme-corp-private-1" not in readings.attribute_values()

    @pytest.mark.parametrize(
        "name", ["", "has spaces in it", "x" * 81, "-leading-dash", "naïve"]
    )
    async def test_a_model_name_that_is_not_plain_is_other(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
        name: str,
    ) -> None:
        stub.body = json.dumps({**_GOOD, "model": name}).encode()

        with recording_metrics() as registry:
            await _decide(_client(session_factory, http, stub.url))
            readings = Readings(registry)

        assert readings.total(DECISION_REQUESTS.name, model="other") == 1
        if name:
            assert name not in readings.attribute_values()

    async def test_only_a_few_model_names_are_kept(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        client = _client(session_factory, http, stub.url)
        names = [f"model-{n}" for n in range(MAX_MODEL_LABELS + 2)]

        with recording_metrics() as registry:
            for name in [*names, names[0]]:
                stub.body = json.dumps({**_GOOD, "model": name}).encode()
                await _decide(client)
            readings = Readings(registry)

        kept = names[:MAX_MODEL_LABELS]
        for name in kept:
            assert readings.total(DECISION_REQUESTS.name, model=name) == (
                2 if name == names[0] else 1
            )
        assert readings.total(DECISION_REQUESTS.name, model="other") == 2

    async def test_an_answer_of_nobody(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        stub.body = json.dumps({**_GOOD, "agent": None}).encode()

        with recording_metrics() as registry:
            await _decide(_client(session_factory, http, stub.url))
            readings = Readings(registry)

        assert readings.total(DECISION_REQUESTS.name, outcome="none") == 1
        assert readings.total(DECISION_REQUESTS.name, outcome="agent") == 0

    async def test_an_answer_without_model_time_still_routes(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        stub.body = json.dumps(
            {k: v for k, v in _GOOD.items() if k != "latency_ms"}
        ).encode()

        with recording_metrics() as registry:
            outcome = await _decide(_client(session_factory, http, stub.url))
            readings = Readings(registry)

        assert isinstance(outcome, Decided) and outcome.answer.agent == "deploy"
        assert readings.count(DECISION_DURATION.name) == 1
        assert readings.count(DECISION_MODEL_TIME.name) == 0

    async def test_a_timeout(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        stub.delay = 2.0

        with recording_metrics() as registry:
            await _decide(_client(session_factory, http, stub.url))
            readings = Readings(registry)

        assert (
            readings.total(DECISION_REQUESTS.name, model="unknown", outcome="failed")
            == 1
        )
        assert (
            readings.total(DECISION_FAILURES.name, model="unknown", reason="timeout")
            == 1
        )
        assert readings.count(DECISION_DURATION.name, model="unknown") == 1
        assert readings.total(DECISION_BACKEND_ERRORS.name) == 0

    async def test_a_name_that_was_not_a_candidate(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        stub.body = json.dumps({**_GOOD, "agent": "docs"}).encode()

        with recording_metrics() as registry:
            await _decide(_client(session_factory, http, stub.url))
            readings = Readings(registry)

        assert (
            readings.total(
                DECISION_FAILURES.name, model="clef-flash", reason="bad_answer"
            )
            == 1
        )
        assert (
            readings.total(DECISION_REQUESTS.name, model="clef-flash", outcome="failed")
            == 1
        )
        assert readings.count(DECISION_CONFIDENCE.name) == 0

    async def test_a_key_the_server_cannot_decrypt_is_not_timed(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        other: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        await _save(
            session_factory,
            TENANT_ZERO_ID,
            backend="endpoint",
            endpoint=other.url,
            api_key="lost-key",
        )
        rotated = Keyring.parse("other:" + "z" * 40, legacy_secret=None)

        with recording_metrics() as registry:
            await _decide(_client(session_factory, http, stub.url, keyring=rotated))
            readings = Readings(registry)

        assert (
            readings.total(
                DECISION_FAILURES.name,
                backend="endpoint",
                model="workspace_endpoint",
                reason="key_unreadable",
            )
            == 1
        )
        assert readings.count(DECISION_DURATION.name) == 0


class TestBackendErrorKind:
    """A failed answer's `error_kind` is counted when it is one Switch knows;
    nothing else in the body is read, so it never reaches a log."""

    @pytest.mark.parametrize(
        ("body", "kind"),
        [
            (
                b'{"detail": "the words of the endpoint", "error_kind": "model_server_unreachable"}',
                "model_server_unreachable",
            ),
            (
                b'{"detail": "the words of the endpoint", "error_kind": "credentials_missing"}',
                "credentials_missing",
            ),
            (
                b'{"detail": "the words of the endpoint", "error_kind": "throttled"}',
                "throttled",
            ),
            (
                b'{"detail": "the words of the endpoint", "error_kind": "the words of the endpoint"}',
                "unknown",
            ),
            (b'{"detail": "the words of the endpoint"}', "unknown"),
            (b"the words of the endpoint", "unknown"),
        ],
    )
    async def test_the_kind_is_counted_and_the_body_is_not_logged(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
        caplog: pytest.LogCaptureFixture,
        body: bytes,
        kind: str,
    ) -> None:
        stub.status = 502
        stub.body = body

        with caplog.at_level(logging.DEBUG), recording_metrics() as registry:
            outcome = await _decide(_client(session_factory, http, stub.url))
            readings = Readings(registry)

        assert isinstance(outcome, Failed) and outcome.reason == "error_status"
        assert (
            readings.total(
                DECISION_BACKEND_ERRORS.name,
                backend="server_default",
                model="unknown",
                kind=kind,
            )
            == 1
        )
        assert "the words of the endpoint" not in caplog.text
        assert "the words of the endpoint" not in outcome.message
        assert "the words of the endpoint" not in readings.attribute_values()


class TestTheDecisionId:
    async def test_it_is_sent_as_the_request_id(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        await _decide(_client(session_factory, http, stub.url))

        [(headers, _)] = stub.received
        assert headers["x-request-id"] == "decision-1"

    async def test_the_test_button_sends_one_of_its_own(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stub: _Stub,
        http: httpx.AsyncClient,
    ) -> None:
        client = _client(session_factory, http, stub.url)

        await client.test(
            backend="default", endpoint=None, api_key=None, threshold=None
        )
        await client.test(
            backend="default", endpoint=None, api_key=None, threshold=None
        )

        [(first, _), (second, _)] = stub.received
        assert first["x-request-id"] and second["x-request-id"]
        assert first["x-request-id"] != second["x-request-id"]
