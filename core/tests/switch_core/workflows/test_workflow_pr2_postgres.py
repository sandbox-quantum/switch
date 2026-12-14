"""Real PostgreSQL integration tests for PR 2:
- ServiceBroker sandbox_dry_run grant decoration & unconnected snapshot grants
- Scoped `handoff_to_linked_room` authorization (`room_links`) & loop guards
- 6 Switch Buddy MCP workflow tools calling `WorkflowService`
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.agent.operations import all_operations
from switch_core.bridges.agent.operations.callctx import (
    CallContext,
    CallerSession,
    call_context,
)
from switch_core.bridges.agent.operations.context import init_operations_protocol
from switch_core.bridges.agent.operations.definitions import (
    add_reaction,
    remove_reaction,
)
from switch_core.bridges.agent.operations.workflows import (
    WORKFLOW_OPERATIONS,
    disable_workflow_operations,
    enable_workflow_operations,
    handoff_to_linked_room,
    workflow_create_draft,
    workflow_get,
    workflow_inject_sandbox_event,
    workflow_set_connector,
    workflow_sweep_sandbox,
    workflow_update_spec,
)
from switch_core.connections.broker import Principal, ServiceBroker
from switch_core.connections.loader import CATALOG
from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    AgentSessionActivityItem,
    Message,
    Room,
    ServiceGrant,
    User,
    room_agents,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.client_store import ClientStore
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.message_store import MessageStore
from switch_core.db.stores.retention_store import RetentionStore
from switch_core.db.stores.room_group_store import RoomGroupStore
from switch_core.db.stores.room_link_store import RoomLinkStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.template_store import TemplateStore
from switch_core.db.stores.user_store import UserStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.delivery.room_triggers import WORKFLOW_HANDOFF_KEY
from switch_core.messages.row import message_row, new_event_id
from switch_core.provisioning.postgres import PostgresProvisioning
from switch_core.room_service import RoomService
from switch_core.tenant_context import tenant_scope
from switch_core.transport.invites import InviteBus
from switch_core.workflows.models import (
    WorkflowAgentSpec,
    WorkflowConnectorSpec,
    WorkflowHandoffSpec,
    WorkflowRoomSpec,
    WorkflowSpec,
    WorkflowTriggerSpec,
)
from switch_core.workflows.service import WorkflowService
from switch_core.workflows.store import WorkflowDraftStore
from tests.conftest import TEST_KEYRING
from tests.routing import router_on
from tests.switch_core.gateway.agent_route_harness import add_agent


class _EmptyClientLifecycle:
    def get_tenant_agent(self, agent_id: str, tenant_id: str) -> None:
        return None

    def get_by_type(self, client_type: str, tenant_id: str) -> list[Any]:
        return []

    def get(self, client_id: str) -> None:
        return None


class _NoPlatforms:
    def adapter_class(self, bridge_type: str) -> None:
        return None


def _build_stack(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[WorkflowService, Any]:
    room_store = RoomStore()
    message_router = router_on(session_factory)
    provisioning = PostgresProvisioning(
        session_factory=session_factory,
        room_store=room_store,
        client_store=ClientStore(),
        router=message_router,
        invites=InviteBus(),
    )
    room_service = RoomService(
        provisioning=provisioning,
        room_store=room_store,
        agent_store=AgentStore(),
        client_lifecycle=_EmptyClientLifecycle(),  # type: ignore[arg-type]
        collab_lifecycle=_NoPlatforms(),  # type: ignore[arg-type]
        collab_bridge_store=CollaborationBridgeStore(),
        resource_service=None,  # type: ignore[arg-type]
        session_factory=session_factory,
        room_cache=MagicMock(),
    )
    wf_service = WorkflowService(
        workflow_store=WorkflowDraftStore(),
        room_store=room_store,
        room_group_store=RoomGroupStore(),
        room_link_store=RoomLinkStore(),
        room_service=room_service,
        message_store=MessageStore(),
        retention_store=RetentionStore(),
        service_connection_store=ServiceConnectionStore(),
        template_store=TemplateStore(),
        message_router=message_router,
    )
    fake_protocol = SimpleNamespace(
        session_factory=session_factory,
        workflow_service=wf_service,
        message_router=message_router,
        connections={},
    )
    return wf_service, fake_protocol


async def _create_owner_and_agent(
    session: AsyncSession, name: str, *, can_manage_agents: bool = False
) -> tuple[User, Agent]:
    user = User(
        name=name,
        email=f"{name}-{uuid.uuid4().hex[:6]}@example.com",
        role="user",
    )
    session.add(user)
    await session.flush()
    await UserStore().add_membership(
        session,
        tenant_id=TENANT_ZERO_ID,
        user_id=user.id,
        role="member",
        organization_role="member",
    )
    agent = await add_agent(
        session, name=f"{name}-bot-{uuid.uuid4().hex[:6]}", owner_id=user.id
    )
    if can_manage_agents:
        agent.can_manage_agents = True
    await session.commit()
    return user, agent


async def _connect_service(
    session: AsyncSession,
    user_id: str,
    service: str,
    *,
    consent: str = "write",
) -> None:
    await ServiceConnectionStore().save_connection(
        session,
        user_id=user_id,
        service=service,
        consent=consent,
        granted_scopes=["read"] if consent == "read" else ["read", "write"],
        account_id=f"acct-{service}-{user_id[:8]}",
        external_identity=f"{service}@example.com",
        encrypted_secret="ciphertext-placeholder",
        oauth_client_id=None,
        method="oauth",
        choices={},
    )
    await session.commit()


def _two_room_spec_dict() -> dict[str, Any]:
    return WorkflowSpec(
        title="PagerDuty & Incident Response",
        rooms=[
            WorkflowRoomSpec(
                key="triage",
                name="#alerts-triage",
                role="Filters alerts.",
                agents=[WorkflowAgentSpec(name="triage-bot", provider="claude")],
                triggers=[
                    WorkflowTriggerSpec(
                        kind="url_pattern", pattern="pagerduty_incident"
                    ),
                    WorkflowTriggerSpec(kind="reaction", emojis=["🚨"]),
                ],
                kickoff="Triage live.",
                connectors=[
                    WorkflowConnectorSpec(service="pagerduty", tier="read"),
                ],
            ),
            WorkflowRoomSpec(
                key="incident",
                name="#incident-room",
                require_private=True,
                role="Investigates SEV-1s.",
                agents=[WorkflowAgentSpec(name="investigator", provider="claude")],
                kickoff="Incident live.",
                connectors=[
                    WorkflowConnectorSpec(service="datadog", tier="read"),
                    WorkflowConnectorSpec(service="notion", tier="write"),
                ],
            ),
        ],
        handoffs=[
            WorkflowHandoffSpec(
                from_room="triage",
                to_room="incident",
                label="when 5xx > 2% or 🚨",
                deterministic_reactions=["🚨"],
            )
        ],
    ).model_dump(mode="json")


class TestServiceBrokerSandboxDryRun:
    async def test_grants_for_enables_sandbox_dry_run_and_synthetic_snapshot_grants(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        wf_service, _ = _build_stack(session_factory)
        fake_datadog_adapter = SimpleNamespace(
            app_set_up=True,
            can_issue=True,
            read_only=False,
            current_client_id=lambda choices: None,
        )
        broker = ServiceBroker(
            session_factory=session_factory,
            keyring=TEST_KEYRING,
            catalog=CATALOG,
            adapters={"datadog": fake_datadog_adapter},  # type: ignore[dict-item]
            organization_apps=None,
            disabled={},
            store=ServiceConnectionStore(),
            token_retention=timedelta(days=30),
            workspace_services=WorkspaceServiceStore(),
            workspace_gate=False,
            public_url=None,
            allow_non_expiring_keys=False,
            feature_flags={"beta_connectors": True},
        )
        with tenant_scope(TENANT_ZERO_ID):
            async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
                owner, agent = await _create_owner_and_agent(session, "sandbox-agent")
                # Connect datadog (connected), leave pagerduty UNCONNECTED.
                await _connect_service(session, owner.id, "datadog", consent="write")
                session.add(
                    ServiceGrant(
                        agent_id=agent.id,
                        owner_id=owner.id,
                        created_by=owner.id,
                        service="datadog",
                        account_id=f"acct-datadog-{owner.id[:8]}",
                        access="write",
                        tool_mode="deny",
                        tools=[],
                        destructive_mode="off",
                        allowed_destructive_tools=[],
                        resources={},
                    )
                )
                await session.commit()

                # Create a sandbox workflow draft and place `agent` inside its triage sandbox room.
                draft = await wf_service.create_draft(
                    session,
                    user=owner,
                    spec=WorkflowSpec.model_validate(_two_room_spec_dict()),
                )
                triage_room_id = draft.rooms[0].room_id
                await session.execute(
                    room_agents.insert().values(
                        tenant_id=TENANT_ZERO_ID,
                        room_id=triage_room_id,
                        agent_id=agent.id,
                    )
                )
                await session.commit()

                # While in sandbox: connected service gets writes_only dry-run,
                # unconnected workflow connector (`pagerduty`) gets mode='all' + snapshot tools.
                sandbox_grants = await broker.grants_for(
                    session, agent, Principal.agent_key()
                )
                by_slug = {g["service"]: g for g in sandbox_grants}
                assert "pagerduty" in by_slug
                assert by_slug["pagerduty"]["sandbox_dry_run"] is True
                assert by_slug["pagerduty"]["sandbox_dry_run_mode"] == "all"
                assert len(by_slug["pagerduty"]["sandbox_snapshot_tools"]) > 0

                # Promote workflow to live -> sandbox_dry_run turns off & synthetic grant disappears.
                await _connect_service(session, owner.id, "pagerduty", consent="read")
                await _connect_service(session, owner.id, "notion", consent="write")
                await wf_service.promote(session, workflow_id=draft.id, user=owner)

                live_grants = await broker.grants_for(
                    session, agent, Principal.agent_key()
                )
                assert all(g["sandbox_dry_run"] is False for g in live_grants)
                assert all(g["sandbox_dry_run_mode"] == "off" for g in live_grants)
                assert "pagerduty" not in {g["service"] for g in live_grants}


class TestHandoffToLinkedRoom:
    async def test_authorized_handoff_refuses_unlinked_and_enforces_loop_guards(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        wf_service, protocol = _build_stack(session_factory)
        init_operations_protocol(protocol)

        with tenant_scope(TENANT_ZERO_ID):
            async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
                owner, agent = await _create_owner_and_agent(session, "handoff")
                draft = await wf_service.create_draft(
                    session,
                    user=owner,
                    spec=WorkflowSpec.model_validate(_two_room_spec_dict()),
                )
                triage_id = draft.rooms[0].room_id
                incident_id = draft.rooms[1].room_id

                # Spawn a separate unrelated room NOT linked from triage.
                other_wf = await wf_service.create_draft(
                    session,
                    user=owner,
                    spec=WorkflowSpec(
                        title="Unrelated",
                        rooms=[WorkflowRoomSpec(key="other", name="#unrelated")],
                    ),
                )
                unrelated_id = other_wf.rooms[0].room_id

                ctx = CallContext(
                    agent_id=agent.id,
                    session_key="sess-1",
                    session=CallerSession(
                        id="sess-1",
                        host_id="host-1",
                        epoch="1",
                        room_id=triage_id,
                        placed_by_controller=True,
                    ),
                )
                with call_context(ctx):
                    # 1. Authorized handoff by workflow room_key succeeds.
                    res = await handoff_to_linked_room(
                        target_room_key="incident",
                        summary="Checkout 5xx error rate reached 4.2%",
                        severity="SEV-1",
                        source_message_id="ev_src_1",
                    )
                    assert res["status"] == "handed_off"
                    assert res["target_room_id"] == incident_id
                    assert res["hop_depth"] == 1
                    assert res["correlation_id"] == "src:ev_src_1"

                    # Verify routed message landed in target room with workflow_handoff metadata.
                    target_msgs = list(
                        await session.scalars(
                            select(Message).where(Message.room_id == incident_id)
                        )
                    )
                    assert len(target_msgs) == 1
                    assert target_msgs[0].content[WORKFLOW_HANDOFF_KEY] is True
                    assert target_msgs[0].content["handoff_severity"] == "SEV-1"

                    # 2. Undeclared / unlinked target room is refused with PermissionError (403).
                    with pytest.raises(
                        PermissionError, match="not an outbound linked room"
                    ):
                        await handoff_to_linked_room(
                            target_room_key=unrelated_id,
                            summary="Should not escape",
                        )

                    # 3. Duplicate correlation_id to the same target room is suppressed.
                    with pytest.raises(
                        ValueError, match="suppressed duplicate handoff"
                    ):
                        await handoff_to_linked_room(
                            target_room_key="incident",
                            summary="Duplicate ping-pong",
                            source_message_id="ev_src_1",
                        )

                    # 4. Hop depth >= 2 is strictly refused by the loop guard.
                    with pytest.raises(ValueError, match="loop guard refused"):
                        await handoff_to_linked_room(
                            target_room_key="incident",
                            summary="Too deep",
                            correlation_id="fresh-corr",
                            hop_depth=2,
                        )


class TestSwitchBuddyWorkflowTools:
    async def test_six_buddy_tools_operate_on_shared_workflow_service(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        wf_service, protocol = _build_stack(session_factory)
        init_operations_protocol(protocol)

        # Confirm workflow operations are hidden until the gated group is enabled,
        # and that `workflow_promote` is never exposed as an agent MCP tool.
        disable_workflow_operations()
        assert "workflow_create_draft" not in all_operations()
        enable_workflow_operations()
        try:
            ops = all_operations()
            for name in (
                "add_reaction",
                "remove_reaction",
                "handoff_to_linked_room",
                "workflow_create_draft",
                "workflow_get",
                "workflow_update_spec",
                "workflow_set_connector",
                "workflow_inject_sandbox_event",
                "workflow_sweep_sandbox",
            ):
                assert name in ops
            assert "workflow_promote" not in ops
            assert WORKFLOW_OPERATIONS == "workflows"

            with tenant_scope(TENANT_ZERO_ID):
                async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
                    owner, buddy = await _create_owner_and_agent(
                        session, "buddy", can_manage_agents=True
                    )
                    low_priv = await add_agent(
                        session,
                        name=f"lowpriv-{uuid.uuid4().hex[:6]}",
                        owner_id=owner.id,
                    )
                    wf_managed = await add_agent(
                        session,
                        name=f"wfowned-{uuid.uuid4().hex[:6]}",
                        owner_id=owner.id,
                    )
                    wf_managed.can_manage_agents = True
                    wf_managed.metadata_ = {"workflow_owner": {"workflow_id": "wf-x"}}
                    await session.commit()

                    # Low-privilege agent (can_manage_agents=False) is refused.
                    with call_context(
                        CallContext(
                            agent_id=low_priv.id, session_key="lp-sess", session=None
                        )
                    ):
                        with pytest.raises(PermissionError, match="not allowed"):
                            await workflow_create_draft(spec=_two_room_spec_dict())

                    # Workflow-managed agent is refused even with can_manage_agents=True.
                    with call_context(
                        CallContext(
                            agent_id=wf_managed.id, session_key="wf-sess", session=None
                        )
                    ):
                        with pytest.raises(PermissionError, match="Workflow-managed"):
                            await workflow_create_draft(spec=_two_room_spec_dict())

                    await _connect_service(
                        session, owner.id, "datadog", consent="read"
                    )

                    ctx = CallContext(
                        agent_id=buddy.id, session_key="buddy-sess", session=None
                    )
                    with call_context(ctx):
                        created = await workflow_create_draft(
                            spec=_two_room_spec_dict()
                        )
                        wf_id = created["id"]
                        assert created["lifecycle"] == "draft"
                        assert created["revision"] == 1
                        assert len(created["rooms"]) == 2

                        fetched = await workflow_get(workflow_id=wf_id)
                        assert fetched["id"] == wf_id

                        updated = await workflow_update_spec(
                            workflow_id=wf_id,
                            expected_revision=1,
                            patch={"title": "Incident Response (Co-Designed)"},
                        )
                        assert updated["revision"] == 2
                        assert updated["title"] == "Incident Response (Co-Designed)"

                        # Stale revision rejected.
                        with pytest.raises(ValueError, match="modified concurrently"):
                            await workflow_update_spec(
                                workflow_id=wf_id,
                                expected_revision=1,
                                patch={"title": "Stale"},
                            )

                        # Read-only ceiling on datadog blocks write tier.
                        with pytest.raises(ValueError, match="ceiling"):
                            await workflow_set_connector(
                                workflow_id=wf_id,
                                room_key="incident",
                                service="datadog",
                                tier="write",
                            )

                        # Inject sandbox chatter via MCP tool, a threaded reply,
                        # and a tool-activity item, and verify `workflow_get` exposes
                        # accurate `thread_root_id`, `event_id`, and `sandbox_tool_traces`.
                        ev_dict = await workflow_inject_sandbox_event(
                            workflow_id=wf_id,
                            room_key="triage",
                            body="Test chatter",
                        )
                        ev_event_id = ev_dict["event_id"]
                        triage_room_id = created["rooms"][0]["room_id"]
                        triage_row = await session.get(Room, triage_room_id)
                        assert triage_row is not None
                        reply_event_id = new_event_id()
                        reply_msg = message_row(
                            room_id=triage_room_id,
                            event_id=reply_event_id,
                            sender_id="@reviewer:test.local",
                            sender_client_id=None,
                            sender_name="pr-reviewer",
                            event_type="m.room.message",
                            content={
                                "msgtype": "m.text",
                                "body": "Threaded reply",
                                "m.relates_to": {
                                    "rel_type": "m.thread",
                                    "event_id": ev_event_id,
                                },
                            },
                            client_txn_id=None,
                        )
                        routed = await wf_service._router.store(
                            session,
                            tenant_id=TENANT_ZERO_ID,
                            room_id=triage_room_id,
                            transport_room_id=triage_row.transport_room_id,
                            message=reply_msg,
                            attachments=[],
                        )
                        session.add(
                            AgentSessionActivityItem(
                                tenant_id=TENANT_ZERO_ID,
                                agent_id=buddy.id,
                                session_id="sess-1",
                                turn_id="turn-1",
                                item_id="item-1",
                                kind="tool-activity",
                                revision=1,
                                status="completed",
                                title="github.get_pull_request",
                                text="GET /repos/org/repo/pulls/1",
                                room_id=triage_room_id,
                                thread_id=ev_event_id,
                                occurred_at=datetime.now(UTC),
                            )
                        )
                        await session.commit()
                        routed.committed()

                        inspected = await workflow_get(workflow_id=wf_id)
                        triage_msgs = inspected["sandbox_conversations"]["triage"]
                        assert len(triage_msgs) == 2
                        assert triage_msgs[0]["event_id"] == ev_event_id
                        assert triage_msgs[0]["thread_root_id"] is None
                        assert triage_msgs[1]["event_id"] == reply_event_id
                        assert triage_msgs[1]["thread_root_id"] == ev_event_id

                        from switch_core.bridges.collaboration.reactions import (
                            to_slack_shortcode,
                            to_unicode_emoji,
                        )

                        assert to_slack_shortcode("🔵") == "large_blue_circle"
                        assert to_slack_shortcode("🟡") == "large_yellow_circle"
                        assert to_slack_shortcode("🔴") == "red_circle"
                        assert to_unicode_emoji(":large_blue_circle:") == "🔵"

                        rx_ctx = CallContext(
                            agent_id=buddy.id,
                            session_key="buddy-sess-rx",
                            session=CallerSession(
                                id="sess-rx",
                                host_id="host-rx",
                                room_id=triage_room_id,
                                epoch=1,
                                placed_by_controller=False,
                            ),
                        )
                        with call_context(rx_ctx):
                            rx_res = await add_reaction(
                                message_id=ev_event_id, emoji="large_blue_circle"
                            )
                            assert rx_res["emoji"] == "🔵"
                            assert rx_res["target_event_id"] == ev_event_id
                            assert rx_res["already_reacted"] is False
                            rx_dup = await add_reaction(
                                message_id=ev_event_id, emoji="🔵"
                            )
                            assert rx_dup["already_reacted"] is True

                        inspected_rx = await workflow_get(workflow_id=wf_id)
                        root_rx = inspected_rx["sandbox_conversations"]["triage"][0][
                            "reactions"
                        ]
                        assert root_rx == [
                            {"emoji": "🔵", "count": 1, "senders": [buddy.name]}
                        ]

                        with call_context(rx_ctx):
                            rm_res = await remove_reaction(
                                message_id=ev_event_id, emoji="🔵"
                            )
                            assert rm_res["emoji"] == "🔵"
                            assert rm_res["removed"] is True
                            rm_again = await remove_reaction(
                                message_id=ev_event_id, emoji=":large_blue_circle:"
                            )
                            assert rm_again["removed"] is False
                            rx_red = await add_reaction(
                                message_id=ev_event_id, emoji="🔴"
                            )
                            assert rx_red["emoji"] == "🔴"
                            assert rx_red["already_reacted"] is False

                        inspected_rx2 = await workflow_get(workflow_id=wf_id)
                        root_rx2 = inspected_rx2["sandbox_conversations"]["triage"][0][
                            "reactions"
                        ]
                        assert root_rx2 == [
                            {"emoji": "🔴", "count": 1, "senders": [buddy.name]}
                        ]

                        triage_tools = inspected["sandbox_tool_traces"]["triage"]
                        assert len(triage_tools) == 1
                        assert triage_tools[0]["tool"] == "github.get_pull_request"
                        assert triage_tools[0]["thread_id"] == ev_event_id

                        swept = await workflow_sweep_sandbox(workflow_id=wf_id)
                        # ev + threaded reply + m.reaction.removed + 🔴 m.reaction
                        assert swept["messages_deleted"] == 4

                        # Human promotion via WorkflowService: refused while unconnected.
                        from switch_core.workflows.service import (
                            WorkflowPromoteBlockedError,
                        )

                        with pytest.raises(
                            WorkflowPromoteBlockedError, match="Connect required service"
                        ):
                            await wf_service.promote(
                                session, workflow_id=wf_id, user=owner
                            )

                        await _connect_service(
                            session, owner.id, "pagerduty", consent="read"
                        )
                        await _connect_service(
                            session, owner.id, "notion", consent="write"
                        )

                        promoted = await wf_service.promote(
                            session, workflow_id=wf_id, user=owner
                        )
                        assert promoted.workflow.lifecycle == "live"
                        assert set(promoted.kickoffs_posted) == {"triage", "incident"}

                        # Live sweep refused via Buddy tool.
                        with pytest.raises(
                            ValueError, match="Cannot sweep live workflow"
                        ):
                            await workflow_sweep_sandbox(workflow_id=wf_id)

                        # Verify DB room state flipped in-place to live.
                        session.expire_all()
                        triage_room = await session.get(
                            Room, promoted.workflow.rooms[0].room_id
                        )
                        assert triage_room is not None
                        assert triage_room.is_sandbox is False
        finally:
            disable_workflow_operations()
