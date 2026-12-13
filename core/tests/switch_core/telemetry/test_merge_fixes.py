"""The defects a third review found after 487 was merged with 491.

Each is the same shape: something that fails silently. A misdirected endpoint
that 404s once per event into a log nobody reads, an identity the relay drops
with a 200, a once-ever claim spent while nothing is listening, and a session
that ends with no event because the path that closed it was not one of the
three that reported.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.api import session_reporter
from switch_core.bridges.agent.api.session_reporter import SessionReporter
from switch_core.bridges.agent.protocol.agent_connections import (
    AGENT_DELETED,
    HEARTBEAT_LAPSED,
    KEY_REISSUED,
    TAKEN_OVER,
    UNRECORDED,
    AgentConnectionRegistry,
    ClientDeclaration,
    Closure,
)
from switch_core.bridges.agent.protocol.positions import OWN_EVENTS
from switch_core.telemetry.pseudonyms import Pseudonyms
from switch_core.telemetry.service import TelemetryService
from switch_core.telemetry.sink import TelemetryRecord

VALID_UUID = "11111111-1111-1111-1111-111111111111"
_ROOM_REFUSED = Closure(code="closed", message="room already claimed", room_id="room")


class _RecordingSink:
    def __init__(self) -> None:
        self.sent: list[TelemetryRecord] = []

    def send(self, record: TelemetryRecord) -> None:
        self.sent.append(record)

    async def aclose(self) -> None:
        return None


def _config(**overrides: object) -> object:
    """A SwitchConfig with only what the validators need, plus overrides."""
    from switch_core.config import SwitchConfig

    base = {
        "db_host": "h",
        "db_port": "5432",
        "db_user": "u",
        "db_password": "p",
        "db_name": "d",
        "matrix_server_name": "test",
        "agent_registration_token": "t",
        "secret_keys": "test:xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
        "gateway_admin_email": "a@b.test",
        "gateway_admin_password": "pw",
    }
    base.update(overrides)  # type: ignore[arg-type]
    return SwitchConfig(**base)  # type: ignore[arg-type]


class TestTheEndpointIsABaseUrl:
    """It changed meaning in the merge — the signal path is appended now — and
    the full logs URL is the form most people have seen written down."""

    def test_a_full_signal_url_is_refused(self) -> None:
        with pytest.raises(ValueError, match="no path of its own"):
            _config(
                telemetry_enabled=True,
                telemetry_endpoint="https://telemetry.switchagents.ai/v1/logs",
            )

    def test_whitespace_is_refused(self) -> None:
        """`urlsplit` puts a trailing space inside the host, so every other
        check passes and the failure names a connection problem instead."""
        with pytest.raises(ValueError, match="whitespace"):
            _config(
                telemetry_enabled=True,
                telemetry_endpoint="https://telemetry.switchagents.ai ",
            )

    def test_a_query_string_is_refused(self) -> None:
        with pytest.raises(ValueError, match="query or"):
            _config(
                telemetry_enabled=True,
                telemetry_endpoint="https://relay.example?token=x",
            )

    def test_a_bare_base_url_is_accepted(self) -> None:
        _config(telemetry_enabled=True, telemetry_endpoint="https://relay.example")

    def test_the_shipped_default_is_valid(self) -> None:
        """The check is worth nothing if the value everyone gets fails it."""
        _config(telemetry_enabled=True)


class TestTheDeploymentIdIsCheckedWhereverItIsSet:
    """Both streams use it now, so the shape check cannot live only on the
    collector's validator — the relay drops a non-UUID with a 200."""

    def test_a_malformed_id_is_refused_with_no_collector(self) -> None:
        with pytest.raises(ValueError, match="must be a UUID"):
            _config(telemetry_enabled=True, deployment_id="acme-prod")

    def test_a_malformed_id_is_refused_even_with_telemetry_off(self) -> None:
        """It is wrong whenever it is set; nothing is gained by waiting until
        it is used."""
        with pytest.raises(ValueError, match="must be a UUID"):
            _config(deployment_id="acme-prod")

    def test_a_uuid_is_accepted(self) -> None:
        _config(telemetry_enabled=True, deployment_id=VALID_UUID)

    def test_an_unset_id_is_fine(self) -> None:
        """The database supplies one; the env var is an override."""
        _config(telemetry_enabled=True)


class TestASessionIsTheAgentNotTheConnection:
    """What filled the first real dashboard, and why.

    Two ordinary things make an agent hold a succession of short connections
    while being, to anyone watching the product, continuously present: a stream
    rejected at the room claim and retried, and a stream whose heartbeat lapsed
    (the TTL is six seconds) closing itself so the client reopens. Reported per
    connection, both are a storm of session pairs seconds apart. Reported per
    agent, neither is a session at all.
    """

    def _reporter(
        self, sink: _RecordingSink, registry: AgentConnectionRegistry
    ) -> SessionReporter:
        service = TelemetryService(
            sink=sink,  # type: ignore[arg-type]
            enabled=True,
            client_id=VALID_UUID,
            version="1.0.0",
            telemetry_environment="prod",
            telemetry_internal=False,
            deployment_kind="self_hosted",
            pseudonyms=Pseudonyms(bytes(32)),
        )
        reporter = SessionReporter(service, registry)
        registry.set_close_listener(reporter.on_close)
        return reporter

    def _open(self, registry: AgentConnectionRegistry, agent: str = "agent-1") -> str:
        connection_id = uuid.uuid4().hex
        registry.open(
            agent_id=agent,
            connection_id=connection_id,
            scope="all",
            delivery_filter="all",
            spawn_capable=False,
            position={OWN_EVENTS: 0},
            declaration=ClientDeclaration(),
            expected_generation=None,
        )
        return connection_id

    async def _stream(
        self, reporter: SessionReporter, registry: AgentConnectionRegistry, cid: str
    ) -> None:
        conn = registry.get(cid)
        assert conn is not None
        await reporter.started(
            SimpleNamespace(metadata_={"known_agent_type": "codex"}, owner_id=None),  # type: ignore[arg-type]
            conn,
        )

    def _names(self, sink: _RecordingSink) -> list[str]:
        return [r.name.removeprefix("switch_core.") for r in sink.sent]

    async def test_a_rejected_stream_reports_nothing(self) -> None:
        """No stream was handed back, so no session began."""
        registry = AgentConnectionRegistry()
        sink = _RecordingSink()
        self._reporter(sink, registry)

        cid = self._open(registry)
        registry.close(cid, _ROOM_REFUSED)
        await _settle()

        assert sink.sent == []

    async def test_twenty_rejected_attempts_report_nothing(self) -> None:
        """The retry loop, as the dashboard actually saw it."""
        registry = AgentConnectionRegistry()
        sink = _RecordingSink()
        self._reporter(sink, registry)

        for _ in range(20):
            cid = self._open(registry)
            registry.close(cid, _ROOM_REFUSED)
        await _settle()

        assert sink.sent == []

    async def test_a_reconnect_within_the_grace_continues_the_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The heartbeat-lapse loop: one session, not one per six seconds."""
        monkeypatch.setattr(session_reporter, "_RECONNECT_GRACE_SECONDS", 0.05)
        registry = AgentConnectionRegistry()
        sink = _RecordingSink()
        reporter = self._reporter(sink, registry)

        for _ in range(5):
            cid = self._open(registry)
            await self._stream(reporter, registry, cid)
            registry.close(cid, HEARTBEAT_LAPSED)
            await asyncio.sleep(0.01)  # well inside the grace period
        await _settle()

        assert self._names(sink) == ["agent_connected"]

    async def test_the_session_ends_once_the_agent_stays_away(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(session_reporter, "_RECONNECT_GRACE_SECONDS", 0.05)
        registry = AgentConnectionRegistry()
        sink = _RecordingSink()
        reporter = self._reporter(sink, registry)

        cid = self._open(registry)
        await self._stream(reporter, registry, cid)
        registry.close(cid, HEARTBEAT_LAPSED)
        await asyncio.sleep(0.15)
        await _settle()

        assert self._names(sink) == ["agent_connected", "agent_disconnected"]
        assert sink.sent[1].properties["reason"] == "heartbeat_lapsed"

    async def test_the_end_is_the_owners_like_the_start(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reported from the grace task, which no request is bound to, but as
        the agent's owner, so a session's two halves join up per person."""
        monkeypatch.setattr(session_reporter, "_RECONNECT_GRACE_SECONDS", 0.05)
        registry = AgentConnectionRegistry()
        sink = _RecordingSink()
        reporter = self._reporter(sink, registry)

        cid = self._open(registry)
        conn = registry.get(cid)
        assert conn is not None
        await reporter.started(
            SimpleNamespace(
                metadata_={"known_agent_type": "codex"}, owner_id="owner-1"
            ),  # type: ignore[arg-type]
            conn,
        )
        registry.close(cid, HEARTBEAT_LAPSED)
        await asyncio.sleep(0.15)
        await _settle()

        owner = Pseudonyms(bytes(32)).of("owner-1").user_id
        assert [r.identity.get("user_id") for r in sink.sent] == [owner, owner]
        # The agent coming and going is never counted as the owner being
        # active: both halves of the session are reported on their behalf.
        assert [r.properties["on_behalf"] for r in sink.sent] == [True, True]

    async def test_the_duration_spans_the_whole_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Not the last connection's lifetime — the span the agent was present,
        across however many reconnects it took."""
        monkeypatch.setattr(session_reporter, "_RECONNECT_GRACE_SECONDS", 0.05)
        registry = AgentConnectionRegistry()
        sink = _RecordingSink()
        reporter = self._reporter(sink, registry)

        cid = self._open(registry)
        await self._stream(reporter, registry, cid)
        reporter._sessions["agent-1"].started_at = time.monotonic() - 300.0
        registry.close(cid, HEARTBEAT_LAPSED)
        await asyncio.sleep(0.15)
        await _settle()

        ended = next(r for r in sink.sent if r.name.endswith("agent_disconnected"))
        assert float(ended.properties["duration_seconds"]) > 299.0

    async def test_a_second_connection_does_not_start_a_second_session(
        self,
    ) -> None:
        registry = AgentConnectionRegistry()
        sink = _RecordingSink()
        reporter = self._reporter(sink, registry)

        for _ in range(3):
            cid = self._open(registry)
            await self._stream(reporter, registry, cid)
        await _settle()

        assert self._names(sink) == ["agent_connected"]

    async def test_closing_one_of_several_connections_ends_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(session_reporter, "_RECONNECT_GRACE_SECONDS", 0.05)
        registry = AgentConnectionRegistry()
        sink = _RecordingSink()
        reporter = self._reporter(sink, registry)

        first = self._open(registry)
        second = self._open(registry)
        await self._stream(reporter, registry, first)
        await self._stream(reporter, registry, second)
        registry.close(first, HEARTBEAT_LAPSED)
        await asyncio.sleep(0.15)
        await _settle()

        assert self._names(sink) == ["agent_connected"]

    async def test_two_agents_are_two_sessions(self) -> None:
        registry = AgentConnectionRegistry()
        sink = _RecordingSink()
        reporter = self._reporter(sink, registry)

        for agent in ("agent-1", "agent-2"):
            cid = self._open(registry, agent)
            await self._stream(reporter, registry, cid)
        await _settle()

        assert self._names(sink) == ["agent_connected", "agent_connected"]

    async def test_the_grace_is_neither_in_the_duration_nor_the_date(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The grace is how long the reporter waits to be sure the agent is
        gone, not time the agent spent online."""
        monkeypatch.setattr(session_reporter, "_RECONNECT_GRACE_SECONDS", 0.3)
        registry = AgentConnectionRegistry()
        sink = _RecordingSink()
        reporter = self._reporter(sink, registry)

        cid = self._open(registry)
        await self._stream(reporter, registry, cid)
        closed_ns = time.time_ns()
        registry.close(cid, HEARTBEAT_LAPSED)
        await asyncio.sleep(0.45)
        await _settle()

        ended = next(r for r in sink.sent if r.name.endswith("agent_disconnected"))
        assert float(ended.properties["duration_seconds"]) < 0.2
        assert abs(ended.timestamp_ns - closed_ns) < 200_000_000

    @pytest.mark.parametrize(
        ("closure", "reason"),
        [
            (AGENT_DELETED, "normal"),
            (KEY_REISSUED, "normal"),
            (TAKEN_OVER, "replaced"),
            (_ROOM_REFUSED, "room_claimed"),
            (UNRECORDED, "error"),
            (HEARTBEAT_LAPSED, "heartbeat_lapsed"),
        ],
    )
    def test_each_ending_has_its_own_reason(
        self, closure: Closure, reason: str
    ) -> None:
        """A deliberate close (the agent deleted, its key re-issued, moved to
        a controller) is `normal`, not `error`."""
        assert session_reporter.end_reason(closure) == reason

    async def test_shutdown_reports_no_ends(self) -> None:
        """Every agent disconnects at once when the process stops; a burst of
        ends saying "the server stopped" is noise, not signal."""
        registry = AgentConnectionRegistry()
        sink = _RecordingSink()
        reporter = self._reporter(sink, registry)

        cid = self._open(registry)
        await self._stream(reporter, registry, cid)
        await reporter.aclose()
        await _settle()

        assert self._names(sink) == ["agent_connected"]

    def test_a_listener_that_raises_does_not_break_the_close(self) -> None:
        """The registry's contract — the connection is closed and handed back —
        must not depend on whoever is watching."""
        registry = AgentConnectionRegistry()
        registry.set_close_listener(lambda conn: (_ for _ in ()).throw(RuntimeError()))
        cid = self._open(registry)

        assert registry.close(cid, HEARTBEAT_LAPSED) is not None
        assert registry.get(cid) is None


class TestTelemetryNeverPreventsBoot:
    """A missing identity row disabled reporting; it must not stop the server.

    The row is seeded by a migration boot runs first, so its absence means a
    schema older than the code or a row deleted by hand. Either way, refusing
    to serve over analytics is the one thing this subsystem must never do.
    """

    async def test_an_unreadable_identity_disables_rather_than_raises(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        from sqlalchemy import delete

        from switch_core.db.models import DeploymentIdentity
        from switch_core.telemetry.setup import build_telemetry

        async with session_factory() as session:
            await session.execute(delete(DeploymentIdentity))
            await session.commit()

        service, installed_at, http = await build_telemetry(
            _config(telemetry_enabled=True),  # type: ignore[arg-type]
            session_factory,
            "1.0.0",
            keeps_deployment_state=True,
        )

        assert service.enabled is False
        assert installed_at is None
        assert http is None

    async def test_it_reports_nothing_rather_than_an_empty_deployment(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        """Off, not "on with a blank id" — the relay drops a payload it cannot
        attribute, silently and with a 200, so sending would look like working."""
        from sqlalchemy import delete

        from switch_core.db.models import DeploymentIdentity
        from switch_core.telemetry.setup import build_telemetry

        async with session_factory() as session:
            await session.execute(delete(DeploymentIdentity))
            await session.commit()

        service, _, _ = await build_telemetry(
            _config(telemetry_enabled=True),  # type: ignore[arg-type]
            session_factory,
            "1.0.0",
            keeps_deployment_state=True,
        )
        service.emit("deployment_started")
        await service.aclose()


class TestACommandLeavesTheServersBookkeeping:
    """A command built beside the server (the room-moderation CLI) reports
    what it does but must not rewrite when the server's reporting began."""

    async def test_a_command_without_telemetry_keeps_the_reporting_start(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        from datetime import UTC, datetime

        from sqlalchemy import delete, select

        from switch_core.db.models import DeploymentIdentity
        from switch_core.telemetry.setup import build_telemetry

        since = datetime(2026, 11, 1, tzinfo=UTC)
        async with session_factory() as session:
            await session.execute(delete(DeploymentIdentity))
            session.add(
                DeploymentIdentity(
                    id=1,
                    client_id=str(uuid.uuid4()),
                    telemetry_enabled_since=since,
                )
            )
            await session.commit()

        service, _, _ = await build_telemetry(
            _config(telemetry_enabled=False),  # type: ignore[arg-type]
            session_factory,
            "1.0.0",
            keeps_deployment_state=False,
        )
        await service.aclose()

        async with session_factory() as session:
            stored = await session.scalar(
                select(DeploymentIdentity.telemetry_enabled_since)
            )
        assert stored == since


async def _settle() -> None:
    """Let a fire-and-forget send run."""
    for _ in range(3):
        await asyncio.sleep(0)
