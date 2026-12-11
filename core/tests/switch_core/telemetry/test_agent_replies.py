"""`agent_first_reply`, `agent_turn_unanswered` and `agent_create_refused`,
against real Postgres where they read it."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.protocol.agent_management import (
    AgentManagementRefused,
    NewManagedAgent,
)
from switch_core.db.audit import AuditAction, record_audit_event
from switch_core.db.models import TENANT_ZERO_ID as TENANT_ZERO
from switch_core.db.models import Agent, ApiKey, Client, User
from switch_core.db.stores.template_install_store import (
    NewInstallResource,
    TemplateInstallStore,
)
from switch_core.management import agent_operations
from switch_core.telemetry import agent_replies
from switch_core.telemetry.agent_replies import report_agent_reply, unanswered_outcome
from switch_core.telemetry.origins import BUDDY_TEMPLATE_ID
from switch_core.telemetry.pseudonyms import Pseudonyms
from switch_core.telemetry.service import TelemetryService
from switch_core.telemetry.sink import TelemetryRecord
from tests.telemetry_records import declared


class _RecordingSink:
    def __init__(self) -> None:
        self.sent: list[TelemetryRecord] = []

    def send(self, record: TelemetryRecord) -> None:
        self.sent.append(record)

    async def aclose(self) -> None:
        return None


def _service(sink: _RecordingSink) -> TelemetryService:
    return TelemetryService(
        sink=sink,
        enabled=True,
        client_id="deployment-uuid",
        version="1.0.0",
        telemetry_environment="prod",
        telemetry_internal=False,
        deployment_kind="self_hosted",
        pseudonyms=Pseudonyms(bytes(32)),
    )


async def _agent(session: AsyncSession) -> Agent:
    slug = uuid.uuid4().hex[:10]
    owner = User(name="owner", email=f"owner-{slug}@test", role="user")
    session.add(owner)
    await session.flush()
    client = Client(
        transport_user_id=f"@agent-{slug}:test", display_name="agent", type="agent"
    )
    key = ApiKey(
        user_id=owner.id,
        key_hash=f"hash-{slug}",
        encrypted_key="",
        label="test",
        type="agent",
    )
    session.add_all([client, key])
    await session.flush()
    agent = Agent(
        name=f"agent-{slug[:6]}",
        description="d",
        agent_type="session_addressable",
        connector_type="claude",
        integration_profile={},
        client_id=client.id,
        api_key_id=key.id,
        owner_id=owner.id,
    )
    session.add(agent)
    await session.flush()
    return agent


async def _buddy(session: AsyncSession) -> Agent:
    buddy = await _agent(session)
    await TemplateInstallStore().create(
        session,
        owner_id=buddy.owner_id,
        source="official",
        template_id=BUDDY_TEMPLATE_ID,
        template_name="switch-buddy",
        revision=1,
        inputs={},
        builtins={},
        resources=[
            NewInstallResource(
                key="buddy", agent_id=buddy.id, room_id=None, fingerprints={}
            )
        ],
    )
    return buddy


@pytest.fixture(autouse=True)
def _fresh_seen() -> None:
    agent_replies._seen.clear()


class TestUnansweredLine:
    def test_the_hosts_lines_are_recognised(self) -> None:
        assert unanswered_outcome("I finished without replying.") == "completed"
        assert (
            unanswered_outcome("I finished without replying. The turn failed: boom.")
            == "failed"
        )

    def test_anything_else_is_not(self) -> None:
        assert unanswered_outcome("Here is your digest.") is None
        assert unanswered_outcome("I finished without replying. Also, hi.") is None


class TestReportAgentReply:
    async def test_a_buddy_made_agents_first_reply_is_reported_once(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            buddy = await _buddy(session)
            made = await _agent(session)
            made.owner_id = buddy.owner_id
            await record_audit_event(
                session,
                tenant_id=TENANT_ZERO,
                actor_user_id=None,
                action=AuditAction.AGENT_CREATED_BY_AGENT,
                target_type="agent",
                target_id=made.id,
                details={"created_by_agent_id": buddy.id},
            )
            await session.commit()
        sink = _RecordingSink()
        service = _service(sink)

        await report_agent_reply(service, session_factory, TENANT_ZERO, made.id, "Hi!")
        agent_replies._seen.clear()  # as after a restart: the claim still holds
        await report_agent_reply(service, session_factory, TENANT_ZERO, made.id, "More")
        await service.aclose()

        (record,) = sink.sent
        properties = declared(record)
        assert record.name == "switch_core.agent_first_reply"
        assert properties["created_by_buddy"] is True
        assert properties["from_template"] is False
        assert properties["agent_origin"] == "other"
        assert properties["seconds_since_agent_created"] >= 0
        # The buddy was made first, but a buddy does not count.
        assert properties["owners_first_agent"] is True
        assert properties["seconds_since_owner_joined"] >= 0
        assert properties["seconds_since_buddy_created"] >= 0

    async def test_an_agent_made_by_hand_is_not_created_by_buddy(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            agent = await _agent(session)
            await session.commit()
        sink = _RecordingSink()
        service = _service(sink)

        await report_agent_reply(service, session_factory, TENANT_ZERO, agent.id, "Hi")
        await service.aclose()

        assert declared(sink.sent[0])["created_by_buddy"] is False

    async def test_a_second_agent_is_not_the_owners_first(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            first = await _agent(session)
            await session.commit()
            second = await _agent(session)
            second.owner_id = first.owner_id
            await session.commit()
        sink = _RecordingSink()
        service = _service(sink)

        await report_agent_reply(service, session_factory, TENANT_ZERO, second.id, "x")
        await service.aclose()

        assert declared(sink.sent[0])["owners_first_agent"] is False

    async def test_the_unanswered_line_is_reported_and_is_not_a_first_reply(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            buddy = await _buddy(session)
            await session.commit()
        sink = _RecordingSink()
        service = _service(sink)

        await report_agent_reply(
            service,
            session_factory,
            TENANT_ZERO,
            buddy.id,
            "I finished without replying. The turn failed.",
        )
        await service.aclose()

        assert [(r.name, declared(r)) for r in sink.sent] == [
            (
                "switch_core.agent_turn_unanswered",
                {"outcome": "failed", "agent_origin": "buddy"},
            )
        ]


def _spec(*, from_template: bool) -> NewManagedAgent:
    return NewManagedAgent(
        name="n",
        description="d",
        display_name=None,
        icon_url=None,
        machine="m",
        provider="claude",
        model=None,
        advanced_config={},
        instructions="",
        directory=None,
        auto_mode=None,
        auto_approve=False,
        isolation="shared",
        start=True,
        from_template=from_template,
    )


class TestCreateRefused:
    @pytest.mark.parametrize(
        ("code", "reason"),
        [
            ("controller_offline", "controller_offline"),
            ("provider_login_expired", "provider_login_expired"),
            ("lease_expired", "other"),
        ],
    )
    async def test_the_reason_code_is_reported(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        code: str,
        reason: str,
    ) -> None:
        sink = _RecordingSink()
        service = _service(sink)
        with patch.object(agent_operations, "current_telemetry", return_value=service):
            await agent_operations.report_create_refused(
                session_factory,
                TENANT_ZERO,
                AgentManagementRefused(code, "no"),
                _spec(from_template=True),
            )
        await service.aclose()

        assert [(r.name, declared(r)) for r in sink.sent] == [
            (
                "switch_core.agent_create_refused",
                {"reason": reason, "from_template": True, "by_buddy": False},
            )
        ]


class TestReviewRegressionFixes:
    async def test_buddy_and_subagent_are_never_owners_first_agent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        from switch_core.db.session_scope import tenant_session

        async with tenant_session(session_factory, TENANT_ZERO) as session:
            buddy = await _buddy(session)
            sub = await _agent(session)
            sub.owner_id = buddy.owner_id
            sub.parent_agent_id = buddy.id
            await session.commit()
            buddy_id, sub_id = buddy.id, sub.id

        agent_replies._seen.discard(buddy_id)
        agent_replies._seen.discard(sub_id)
        sink = _RecordingSink()
        service = _service(sink)
        await report_agent_reply(service, session_factory, TENANT_ZERO, buddy_id, "Hi!")
        await report_agent_reply(
            service, session_factory, TENANT_ZERO, sub_id, "Working on it"
        )
        await service.aclose()

        by_origin = [
            declared(r) for r in sink.sent if r.name == "switch_core.agent_first_reply"
        ]
        assert len(by_origin) == 2
        assert all(props["owners_first_agent"] is False for props in by_origin)

    async def test_transient_failure_does_not_poison_seen_or_claim(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        from switch_core.db.session_scope import tenant_session

        async with tenant_session(session_factory, TENANT_ZERO) as session:
            agent = await _agent(session)
            await session.commit()
            agent_id = agent.id

        agent_replies._seen.discard(agent_id)
        sink = _RecordingSink()
        service = _service(sink)
        with patch.object(
            agent_replies, "agent_origins", side_effect=RuntimeError("db blip")
        ):
            await report_agent_reply(
                service, session_factory, TENANT_ZERO, agent_id, "first try"
            )
        assert agent_id not in agent_replies._seen
        assert sink.sent == []

        await report_agent_reply(
            service, session_factory, TENANT_ZERO, agent_id, "second try"
        )
        await service.aclose()
        assert agent_id in agent_replies._seen
        assert [r.name for r in sink.sent] == ["switch_core.agent_first_reply"]

    async def test_media_reply_counts_as_first_reply_without_unanswered_check(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        from switch_core.db.session_scope import tenant_session

        async with tenant_session(session_factory, TENANT_ZERO) as session:
            agent = await _agent(session)
            await session.commit()
            agent_id = agent.id

        agent_replies._seen.discard(agent_id)
        sink = _RecordingSink()
        service = _service(sink)
        await report_agent_reply(
            service,
            session_factory,
            TENANT_ZERO,
            agent_id,
            agent_replies.UNANSWERED_PREFIX,
            check_unanswered=False,
        )
        await service.aclose()
        assert [r.name for r in sink.sent] == ["switch_core.agent_first_reply"]

    async def test_gateway_create_refusal_reports_agent_create_refused(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock

        from switch_core.management import gateway_routes
        from switch_core.management.errors import ManagementError

        sink = _RecordingSink()
        service = _service(sink)
        management = MagicMock()
        management.create_managed_agent = AsyncMock(
            side_effect=ManagementError(409, "controller_offline", "offline")
        )
        with (
            patch.object(agent_operations, "current_telemetry", return_value=service),
            patch.object(gateway_routes, "require_tenant_id", return_value=TENANT_ZERO),
            pytest.raises(ManagementError),
        ):
            await gateway_routes.create_managed_agent(
                body=MagicMock(),
                session=MagicMock(),
                user=SimpleNamespace(id="u-1"),  # type: ignore[arg-type]
                management=management,
                protocol=MagicMock(),
            )
        await service.aclose()
        assert [(r.name, declared(r)) for r in sink.sent] == [
            (
                "switch_core.agent_create_refused",
                {
                    "reason": "controller_offline",
                    "from_template": False,
                    "by_buddy": False,
                },
            )
        ]
