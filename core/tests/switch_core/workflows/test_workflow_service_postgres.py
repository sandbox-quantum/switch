"""Real PostgreSQL integration, RLS, and Gateway HTTP tests for Switch Workflows."""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import insert, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    TENANT_ZERO_ID,
    Agent,
    ApiKey,
    Client,
    Message,
    Room,
    Tenant,
    User,
    WorkflowDraft,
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
from switch_core.gateway.auth import get_current_user, get_tenant_is_admin
from switch_core.gateway.dependencies import get_session
from switch_core.gateway.workflows import (
    router as workflows_router,
)
from switch_core.gateway.workflows import (
    workflow_error_response,
)
from switch_core.provisioning.postgres import PostgresProvisioning
from switch_core.room_service import RoomService
from switch_core.tenant_context import tenant_scope
from switch_core.transport.invites import InviteBus
from switch_core.workflows.models import (
    RoomChannelBinding,
    WorkflowAgentSpec,
    WorkflowConnectorSpec,
    WorkflowHandoffSpec,
    WorkflowParamSpec,
    WorkflowRoomSpec,
    WorkflowSkillSpec,
    WorkflowSpec,
    WorkflowSpecPatch,
    WorkflowTriggerSpec,
)
from switch_core.workflows.service import (
    WorkflowCeilingExceededError,
    WorkflowError,
    WorkflowLiveRoomSweepError,
    WorkflowNotFoundError,
    WorkflowPromoteBlockedError,
    WorkflowQuotaExceededError,
    WorkflowRevisionConflictError,
    WorkflowService,
)
from switch_core.workflows.store import WorkflowDraftStore
from tests.conftest import RLSHarness
from tests.routing import router_on
from tests.switch_core.gateway.test_app_route_mounting import _app as build_gateway_app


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


def _build_workflow_service(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    max_active_sandboxes: int = 10,
) -> WorkflowService:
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
    return WorkflowService(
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
        max_active_sandboxes=max_active_sandboxes,
    )


async def _create_user(
    session: AsyncSession,
    name: str,
    *,
    tenant_id: str = TENANT_ZERO_ID,
    role: str = "member",
) -> User:
    user = User(
        name=name, email=f"{name}-{uuid.uuid4().hex[:6]}@example.com", role="user"
    )
    session.add(user)
    await session.flush()
    await UserStore().add_membership(
        session,
        tenant_id=tenant_id,
        user_id=user.id,
        role=role,
        organization_role="org_admin" if role == "admin" else "member",
    )
    await session.commit()
    return user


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


def _incident_spec() -> WorkflowSpec:
    return WorkflowSpec(
        title="PagerDuty & Incident Response",
        description="Two-room incident response workflow.",
        params={
            "incident": WorkflowParamSpec(
                type="string", label="Incident", default="Checkout 5xx"
            )
        },
        rooms=[
            WorkflowRoomSpec(
                key="triage",
                name="#alerts-triage",
                require_private=False,
                role="Filters noisy alerts and checks health.",
                agents=[WorkflowAgentSpec(name="triage-bot", provider="claude")],
                triggers=[
                    WorkflowTriggerSpec(
                        kind="url_pattern", pattern="pagerduty_incident"
                    ),
                    WorkflowTriggerSpec(kind="reaction", emojis=["🚨"]),
                ],
                skills=[WorkflowSkillSpec(id="sev-triage")],
                kickoff="Alerts triage is live. Drop PagerDuty links or react 🚨.",
                connectors=[
                    WorkflowConnectorSpec(service="pagerduty", tier="read"),
                ],
            ),
            WorkflowRoomSpec(
                key="incident",
                name="#incident-room",
                require_private=True,
                role="Investigates deploys and drafts postmortems.",
                agents=[
                    WorkflowAgentSpec(name="deploy-investigator", provider="claude"),
                    WorkflowAgentSpec(name="postmortem-scribe", provider="gemini"),
                ],
                skills=[WorkflowSkillSpec(id="postmortem-drafter")],
                kickoff="Incident room active.",
                connectors=[
                    WorkflowConnectorSpec(service="datadog", tier="read"),
                    WorkflowConnectorSpec(service="github", tier="read"),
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
                agent_criteria="Escalate SEV-1 incidents.",
            )
        ],
    )


def _single_room_spec(title: str = "PR Review Express") -> WorkflowSpec:
    return WorkflowSpec(
        title=title,
        rooms=[
            WorkflowRoomSpec(
                key="reviews",
                name="#pr-reviews",
                role="Reviews incoming PRs.",
                agents=[WorkflowAgentSpec(name="pr-reviewer", provider="claude")],
                triggers=[WorkflowTriggerSpec(kind="url_pattern", pattern="github_pr")],
                kickoff="PR Review Express is live.",
                connectors=[WorkflowConnectorSpec(service="github", tier="read")],
            )
        ],
    )


class TestWorkflowLifecyclePostgres:
    async def test_create_multi_room_draft_spawns_sandbox_rooms_group_and_links(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        service = _build_workflow_service(session_factory)
        with tenant_scope(TENANT_ZERO_ID):
            async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
                user = await _create_user(session, "alice")
                detail = await service.create_draft(
                    session, user=user, spec=_incident_spec()
                )

                assert detail.lifecycle == "draft"
                assert detail.revision == 1
                assert detail.group_id is not None
                assert detail.counts.rooms == 2
                assert detail.counts.agents == 3
                assert detail.counts.handoffs == 1
                assert len(detail.rooms) == 2
                assert all(r.is_sandbox for r in detail.rooms)
                assert all(r.bridge_id is None for r in detail.rooms)

                # Unconnected connectors report dry_run=True in sandbox.
                by_slug = {c.service: c for c in detail.connectors}
                assert by_slug["pagerduty"].connected is False
                assert by_slug["pagerduty"].dry_run is True
                assert by_slug["notion"].dry_run is True

                # RoomLink persisted in Postgres between the two sandbox rooms.
                links = await RoomLinkStore().list_all(session)
                triage_id = detail.rooms[0].room_id
                incident_id = detail.rooms[1].room_id
                assert (triage_id, incident_id, "when 5xx > 2% or 🚨") in links

    async def test_optimistic_locking_rejects_stale_revision(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        service = _build_workflow_service(session_factory)
        with tenant_scope(TENANT_ZERO_ID):
            async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
                user = await _create_user(session, "bob")
                created = await service.create_draft(
                    session, user=user, spec=_single_room_spec()
                )
                assert created.revision == 1

                updated = await service.update_spec(
                    session,
                    workflow_id=created.id,
                    user=user,
                    expected_revision=1,
                    patch=WorkflowSpecPatch(title="PR Review v2"),
                )
                assert updated.revision == 2
                assert updated.title == "PR Review v2"

                # Stale revision 1 must fail with 409 conflict.
                with pytest.raises(WorkflowRevisionConflictError) as exc_info:
                    await service.update_spec(
                        session,
                        workflow_id=created.id,
                        user=user,
                        expected_revision=1,
                        patch=WorkflowSpecPatch(title="Stale overwrite"),
                    )
                assert exc_info.value.status_code == 409
                assert exc_info.value.extra["current_revision"] == 2

    async def test_connect_level_ceiling_blocks_write_and_destructive_grants(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        service = _build_workflow_service(session_factory)
        with tenant_scope(TENANT_ZERO_ID):
            async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
                user = await _create_user(session, "carol")
                # User connected Datadog with Read-only ceiling.
                await _connect_service(session, user.id, "datadog", consent="read")

                draft = await service.create_draft(
                    session, user=user, spec=_incident_spec()
                )

                # Read tier succeeds.
                ok = await service.set_connector(
                    session,
                    workflow_id=draft.id,
                    user=user,
                    room_key="incident",
                    service="datadog",
                    tier="read",
                )
                by_slug = {c.service: c for c in ok.connectors}
                assert by_slug["datadog"].ceiling == "read"
                assert by_slug["datadog"].connected is True
                assert by_slug["datadog"].dry_run is False

                # Write & Destructive tiers exceed Read-only ceiling -> 409.
                for forbidden in ("write", "destructive"):
                    with pytest.raises(WorkflowCeilingExceededError) as exc_info:
                        await service.set_connector(
                            session,
                            workflow_id=draft.id,
                            user=user,
                            room_key="incident",
                            service="datadog",
                            tier=forbidden,  # type: ignore[arg-type]
                        )
                    assert exc_info.value.status_code == 409
                    assert exc_info.value.extra["ceiling"] == "read"

    async def test_sandbox_events_sweep_promote_and_live_sweep_refusal(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        service = _build_workflow_service(session_factory)
        with tenant_scope(TENANT_ZERO_ID):
            async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
                user = await _create_user(session, "dana")
                draft = await service.create_draft(
                    session, user=user, spec=_incident_spec()
                )

                # Inject sample event matching PagerDuty URL + 🚨 handoff reaction.
                ev = await service.inject_sandbox_event(
                    session,
                    workflow_id=draft.id,
                    user=user,
                    room_key="triage",
                    body="SEV-1 alert https://acme.pagerduty.com/incidents/P98765",
                    reaction="🚨",
                )
                assert ev.seq == 1
                assert any(
                    m.pattern == "pagerduty_incident" for m in ev.matched_triggers
                )
                assert any(m.reaction == "rotating_light" for m in ev.matched_triggers)
                assert len(ev.matched_handoffs) == 1
                assert ev.matched_handoffs[0].to_room == "incident"

                # Sweep sandbox clears messages and bumps seq_floor.
                swept = await service.sweep_sandbox(
                    session, workflow_id=draft.id, user=user
                )
                assert swept.messages_deleted == 1
                triage_room = await session.get(Room, draft.rooms[0].room_id)
                assert triage_room is not None
                assert triage_room.seq_floor == 1

                # Inject one more chatter message before Go Live to prove promote sweeps it.
                ev2 = await service.inject_sandbox_event(
                    session,
                    workflow_id=draft.id,
                    user=user,
                    room_key="triage",
                    body="Another sandbox test message",
                )
                assert ev2.seq == 2

                # Promote blocked when connectors are unconnected -> 409 listing all 4.
                with pytest.raises(WorkflowPromoteBlockedError) as blocked:
                    await service.promote(session, workflow_id=draft.id, user=user)
                assert blocked.value.status_code == 409
                assert set(blocked.value.extra["missing_connectors"]) == {
                    "datadog",
                    "github",
                    "notion",
                    "pagerduty",
                }

                # Connect all required services (respecting ceilings).
                await _connect_service(session, user.id, "pagerduty", consent="read")
                await _connect_service(session, user.id, "datadog", consent="read")
                await _connect_service(session, user.id, "github", consent="read")
                await _connect_service(session, user.id, "notion", consent="write")

                # `require_private` room refuses public channel binding -> 409.
                with pytest.raises(WorkflowPromoteBlockedError) as priv_err:
                    await service.promote(
                        session,
                        workflow_id=draft.id,
                        user=user,
                        channel_bindings={
                            "incident": RoomChannelBinding(
                                bridge_id="bridge-1",
                                channel_type="channel_public",
                            )
                        },
                    )
                assert priv_err.value.extra["private_channel_violations"] == [
                    "incident"
                ]

                # Clean up & Go Live succeeds, sweeps sandbox chatter, flips rooms live,
                # posts kickoff messages, and saves reusable team template.
                promoted = await service.promote(
                    session,
                    workflow_id=draft.id,
                    user=user,
                    save_as_template=True,
                    template_name="Incident Response Team Template",
                )
                assert promoted.workflow.lifecycle == "live"
                assert promoted.messages_swept == 1
                assert set(promoted.kickoffs_posted) == {"triage", "incident"}
                assert promoted.saved_template_id is not None
                assert all(not r.is_sandbox for r in promoted.workflow.rooms)
                assert all(not c.dry_run for c in promoted.workflow.connectors)

                # Saved template preserves reusable params in TemplateStore.
                saved_tmpl = await TemplateStore().get(
                    session, promoted.saved_template_id
                )
                assert saved_tmpl is not None
                assert "incident:" in saved_tmpl.content

                # Only kickoff message remains in triage room (test chatter is gone).
                msgs = list(
                    await session.scalars(
                        select(Message)
                        .where(Message.room_id == draft.rooms[0].room_id)
                        .order_by(Message.seq)
                    )
                )
                assert len(msgs) == 1
                assert (
                    msgs[0].body
                    == "Alerts triage is live. Drop PagerDuty links or react 🚨."
                )
                assert msgs[0].seq > 2

                # Sweeping a live workflow is strictly refused with 409 and deletes 0 rows.
                with pytest.raises(WorkflowLiveRoomSweepError) as live_err:
                    await service.sweep_sandbox(
                        session, workflow_id=draft.id, user=user
                    )
                assert live_err.value.status_code == 409
                remaining = list(
                    await session.scalars(
                        select(Message).where(Message.room_id == draft.rooms[0].room_id)
                    )
                )
                assert len(remaining) == 1

    async def test_fork_sandbox_and_apply_to_live_preserves_live_until_applied(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        service = _build_workflow_service(session_factory)
        with tenant_scope(TENANT_ZERO_ID):
            async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
                user = await _create_user(session, "erin")
                await _connect_service(session, user.id, "github", consent="write")

                draft = await service.create_draft(
                    session, user=user, spec=_single_room_spec()
                )
                live = (
                    await service.promote(session, workflow_id=draft.id, user=user)
                ).workflow
                live_room_id = live.rooms[0].room_id

                # Fork live workflow into an isolated sandbox.
                fork = await service.fork_sandbox(
                    session, workflow_id=live.id, user=user
                )
                assert fork.lifecycle == "sandbox_fork"
                assert fork.parent_workflow_id == live.id
                assert fork.rooms[0].is_sandbox is True
                assert fork.rooms[0].room_id != live_room_id

                # Edit the fork to add a second escalation room & handoff.
                fork_spec = fork.spec
                updated_fork = await service.update_spec(
                    session,
                    workflow_id=fork.id,
                    user=user,
                    expected_revision=fork.revision,
                    patch=WorkflowSpecPatch(
                        title="PR Review + Security Escalation",
                        rooms=[
                            fork_spec.rooms[0],
                            WorkflowRoomSpec(
                                key="security",
                                name="#security-escalations",
                                require_private=True,
                                role="Handles security-sensitive PRs.",
                                agents=[
                                    WorkflowAgentSpec(
                                        name="sec-reviewer", provider="claude"
                                    )
                                ],
                                connectors=[
                                    WorkflowConnectorSpec(service="github", tier="read")
                                ],
                            ),
                        ],
                        handoffs=[
                            WorkflowHandoffSpec(
                                from_room="reviews",
                                to_room="security",
                                label="when auth or crypto files change",
                            )
                        ],
                    ),
                )
                assert len(updated_fork.rooms) == 2

                # Live workflow is still untouched (1 room) before apply_to_live.
                live_before = await service.get_workflow(
                    session, workflow_id=live.id, user=user
                )
                assert len(live_before.rooms) == 1

                # Apply fork back to live.
                live_after = await service.apply_to_live(
                    session, fork_workflow_id=fork.id, user=user
                )
                assert live_after.lifecycle == "live"
                assert live_after.title == "PR Review + Security Escalation"
                assert len(live_after.rooms) == 2
                # Original live room kept in-place; new room spawned as live (not sandbox).
                assert live_after.rooms[0].room_id == live_room_id
                assert all(not r.is_sandbox for r in live_after.rooms)

                # Fork is now archived.
                archived_fork = await service.get_workflow(
                    session, workflow_id=fork.id, user=user
                )
                assert archived_fork.lifecycle == "archived"

    async def test_sandbox_quota_and_owner_isolation(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        service = _build_workflow_service(session_factory, max_active_sandboxes=2)
        with tenant_scope(TENANT_ZERO_ID):
            async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
                alice = await _create_user(session, "alice-q")
                bob = await _create_user(session, "bob-q")

                wf1 = await service.create_draft(
                    session, user=alice, spec=_single_room_spec("Draft 1")
                )
                await service.create_draft(
                    session, user=alice, spec=_single_room_spec("Draft 2")
                )

                # 3rd active sandbox hits quota -> 429.
                with pytest.raises(WorkflowQuotaExceededError) as quota_err:
                    await service.create_draft(
                        session, user=alice, spec=_single_room_spec("Draft 3")
                    )
                assert quota_err.value.status_code == 429

                # Archiving frees a slot.
                await service.archive_workflow(session, workflow_id=wf1.id, user=alice)
                wf3 = await service.create_draft(
                    session, user=alice, spec=_single_room_spec("Draft 3")
                )
                assert wf3.lifecycle == "draft"

                # Bob cannot see or touch Alice's workflow in the same tenant.
                with pytest.raises(WorkflowNotFoundError):
                    await service.get_workflow(session, workflow_id=wf3.id, user=bob)


class TestWorkflowRowLevelSecurity:
    async def test_rls_isolates_workflow_drafts_across_tenants(
        self, rls_harness: RLSHarness
    ) -> None:
        tenant_a = str(uuid.uuid4())
        tenant_b = str(uuid.uuid4())
        async with rls_harness.owner() as session:
            await session.execute(
                insert(Tenant).values(
                    [
                        {
                            "id": tenant_a,
                            "slug": f"ta-{tenant_a[:6]}",
                            "name": "Tenant A",
                        },
                        {
                            "id": tenant_b,
                            "slug": f"tb-{tenant_b[:6]}",
                            "name": "Tenant B",
                        },
                    ]
                )
            )
            user_a = User(
                name="rls-a", email=f"rls-a-{tenant_a[:6]}@example.com", role="user"
            )
            session.add(user_a)
            await session.commit()
            user_a_id = user_a.id

        store = WorkflowDraftStore()
        async with tenant_session(rls_harness.restricted, tenant_a) as session:
            draft = WorkflowDraft(
                owner_id=user_a_id,
                title="Tenant A Secret Workflow",
                lifecycle="draft",
                revision=1,
                spec_json=_single_room_spec().model_dump(mode="json"),
                compiled_yaml="version: 2\nresources: {}\n",
            )
            await store.create(session, draft)
            await session.commit()
            draft_id = draft.id

        # Tenant B cannot read Tenant A's workflow under Postgres RLS.
        async with tenant_session(rls_harness.restricted, tenant_b) as session:
            assert await store.get(session, draft_id) is None
            assert await store.list_for_owner(session, user_a_id) == []

        # Tenant A cannot move its own row into Tenant B (`WITH CHECK`).
        async with tenant_session(rls_harness.restricted, tenant_a) as session:
            with pytest.raises(DBAPIError, match="row-level security"):
                await session.execute(
                    update(WorkflowDraft)
                    .where(WorkflowDraft.id == draft_id)
                    .values(tenant_id=tenant_b)
                )


class TestWorkflowGatewayRoutes:
    def test_gateway_app_mounts_all_workflow_routes(self) -> None:
        # Off by default when `workflows` feature flag is disabled.
        app_off = build_gateway_app()
        paths_off = {route.path for route in app_off.routes}  # type: ignore[attr-defined]
        assert "/workflows" not in paths_off

        # Mounted when `workflows` feature flag is enabled.
        app = build_gateway_app(feature_flags_enabled="workflows")
        paths = {route.path for route in app.routes}  # type: ignore[attr-defined]
        expected = {
            "/workflows",
            "/workflows/{workflow_id}",
            "/workflows/{workflow_id}/rooms/{room_key}/connectors/{service_slug}",
            "/workflows/{workflow_id}/sandbox/events",
            "/workflows/{workflow_id}/sandbox/sweep",
            "/workflows/{workflow_id}/promote",
            "/workflows/{workflow_id}/fork-sandbox",
            "/workflows/{workflow_id}/apply-to-live",
        }
        assert expected <= paths

    async def test_http_end_to_end_draft_sweep_promote_and_fork(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        wf_service = _build_workflow_service(session_factory)
        with tenant_scope(TENANT_ZERO_ID):
            async with tenant_session(session_factory, TENANT_ZERO_ID) as setup_session:
                user = await _create_user(setup_session, "http-user")
                await _connect_service(setup_session, user.id, "github", consent="read")

            app = FastAPI()
            app.state.workflow_service = wf_service
            app.add_exception_handler(WorkflowError, workflow_error_response)  # type: ignore[arg-type]
            app.include_router(workflows_router, prefix="/workflows")

            async def _override_user() -> User:
                return user

            async def _override_is_admin() -> bool:
                return False

            async def _override_session():
                async with tenant_session(session_factory, TENANT_ZERO_ID) as s:
                    yield s

            app.dependency_overrides[get_current_user] = _override_user
            app.dependency_overrides[get_tenant_is_admin] = _override_is_admin
            app.dependency_overrides[get_session] = _override_session

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://testserver"
            ) as client:
                # 1. Create draft
                resp = await client.post(
                    "/workflows",
                    json={"spec": _single_room_spec().model_dump(mode="json")},
                )
                assert resp.status_code == 201, resp.text
                wf = resp.json()
                wf_id = wf["id"]
                assert wf["revision"] == 1
                assert wf["rooms"][0]["is_sandbox"] is True

                # 2. List & Get
                list_resp = await client.get("/workflows")
                assert list_resp.status_code == 200
                assert any(item["id"] == wf_id for item in list_resp.json())

                get_resp = await client.get(f"/workflows/{wf_id}")
                assert get_resp.status_code == 200
                assert get_resp.json()["title"] == "PR Review Express"

                # 3. Ceiling enforcement over HTTP (github connected as read -> write = 409)
                ceil_resp = await client.put(
                    f"/workflows/{wf_id}/rooms/reviews/connectors/github",
                    json={"tier": "write"},
                )
                assert ceil_resp.status_code == 409
                assert ceil_resp.json()["code"] == "connector_ceiling_exceeded"

                # 4. Patch with optimistic lock + stale revision 409
                patch_ok = await client.patch(
                    f"/workflows/{wf_id}",
                    json={"expected_revision": 1, "patch": {"title": "PR Express"}},
                )
                assert patch_ok.status_code == 200
                assert patch_ok.json()["revision"] == 2

                patch_stale = await client.patch(
                    f"/workflows/{wf_id}",
                    json={"expected_revision": 1, "patch": {"title": "Stale"}},
                )
                assert patch_stale.status_code == 409
                assert patch_stale.json()["code"] == "revision_conflict"

                # 5. Inject sandbox event & sweep
                ev_resp = await client.post(
                    f"/workflows/{wf_id}/sandbox/events",
                    json={
                        "room_key": "reviews",
                        "body": "Review https://github.com/acme/api/pull/42",
                    },
                )
                assert ev_resp.status_code == 201
                assert ev_resp.json()["matched_triggers"][0]["pattern"] == "github_pr"

                sweep_resp = await client.post(f"/workflows/{wf_id}/sandbox/sweep")
                assert sweep_resp.status_code == 200
                assert sweep_resp.json()["messages_deleted"] == 1

                # 6. Promote -> Live, then refuse live sweep with 409
                promote_resp = await client.post(f"/workflows/{wf_id}/promote", json={})
                assert promote_resp.status_code == 200, promote_resp.text
                assert promote_resp.json()["workflow"]["lifecycle"] == "live"

                live_sweep = await client.post(f"/workflows/{wf_id}/sandbox/sweep")
                assert live_sweep.status_code == 409
                assert live_sweep.json()["code"] == "cannot_sweep_live_room"

                # 7. Fork sandbox & apply back to live
                fork_resp = await client.post(f"/workflows/{wf_id}/fork-sandbox")
                assert fork_resp.status_code == 201
                fork_id = fork_resp.json()["id"]

                apply_resp = await client.post(
                    f"/workflows/{fork_id}/apply-to-live", json={}
                )
                assert apply_resp.status_code == 200
                assert apply_resp.json()["lifecycle"] == "live"

                # 8. Export portable YAML, re-import into a new draft, delete & restore (Undo)
                export_resp = await client.get(f"/workflows/{wf_id}/export")
                assert export_resp.status_code == 200
                export_body = export_resp.json()
                assert export_body["filename"].endswith(".workflow.yaml")
                assert "switch.workflow/v1" in export_body["yaml_text"]

                import_resp = await client.post(
                    "/workflows/import",
                    json={"yaml_text": export_body["yaml_text"]},
                )
                assert import_resp.status_code == 201, import_resp.text
                imported_id = import_resp.json()["id"]
                assert imported_id != wf_id
                assert import_resp.json()["lifecycle"] == "draft"

                del_resp = await client.delete(f"/workflows/{imported_id}")
                assert del_resp.status_code == 200
                assert del_resp.json()["lifecycle"] == "archived"

                restore_resp = await client.post(f"/workflows/{imported_id}/restore")
                assert restore_resp.status_code == 200, restore_resp.text
                assert restore_resp.json()["lifecycle"] == "draft"


async def _seed_test_agent(
    session: AsyncSession,
    *,
    user: User,
    name: str,
    metadata: dict,
) -> Agent:
    suffix = uuid.uuid4().hex[:8]
    client = Client(
        id=str(uuid.uuid4()),
        tenant_id=TENANT_ZERO_ID,
        transport_user_id=f"@{name}-{suffix}:test.local",
        display_name=name,
        type="agent",
        user_id=None,
    )
    key = ApiKey(
        id=str(uuid.uuid4()),
        tenant_id=TENANT_ZERO_ID,
        user_id=user.id,
        key_hash=f"hash-{suffix}",
        encrypted_key=f"enc-{suffix}",
        label=name,
        type="agent",
    )
    session.add_all([client, key])
    await session.flush()
    agent = Agent(
        id=str(uuid.uuid4()),
        tenant_id=TENANT_ZERO_ID,
        name=f"{name}-{suffix}",
        display_name=name,
        description=f"Test agent {name}",
        agent_type="managed",
        connector_type="mcp",
        integration_profile={},
        client_id=client.id,
        api_key_id=key.id,
        owner_id=user.id,
        metadata_=metadata,
    )
    session.add(agent)
    await session.flush()
    return agent


class TestWorkflowAgentLifecyclePostgres:
    async def test_archive_cleans_owned_sandbox_agents_without_touching_existing_agents(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        wf_service = _build_workflow_service(session_factory)
        with tenant_scope(TENANT_ZERO_ID):
            async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
                user = await _create_user(session, "lifecycle-user")
                await _connect_service(session, user.id, "github", consent="read")
                draft = await wf_service.create_draft(
                    session, user=user, spec=_single_room_spec()
                )
                room_id = draft.rooms[0].room_id

                owned_agent = await _seed_test_agent(
                    session,
                    user=user,
                    name="pr-reviewer",
                    metadata={
                        "workflow_owner": {
                            "workflow_id": draft.id,
                            "room_key": "reviews",
                            "is_sandbox": True,
                            "workflow_title": draft.title,
                        }
                    },
                )
                existing_agent = await _seed_test_agent(
                    session,
                    user=user,
                    name="my-teammate",
                    metadata={},
                )
                await session.execute(
                    room_agents.insert().values(
                        [
                            {
                                "tenant_id": TENANT_ZERO_ID,
                                "room_id": room_id,
                                "agent_id": owned_agent.id,
                            },
                            {
                                "tenant_id": TENANT_ZERO_ID,
                                "room_id": room_id,
                                "agent_id": existing_agent.id,
                            },
                        ]
                    )
                )
                await session.commit()

                owned_id = owned_agent.id
                existing_id = existing_agent.id

                # Archiving the draft deletes ONLY the workflow-owned sandbox agent.
                await wf_service.archive_workflow(
                    session, workflow_id=draft.id, user=user
                )
                session.expire_all()
                assert await session.get(Agent, owned_id) is None
                assert await session.get(Agent, existing_id) is not None

    async def test_promote_graduates_workflow_owned_agent_to_live_in_place(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        wf_service = _build_workflow_service(session_factory)
        with tenant_scope(TENANT_ZERO_ID):
            async with tenant_session(session_factory, TENANT_ZERO_ID) as session:
                user = await _create_user(session, "grad-user")
                await _connect_service(session, user.id, "github", consent="read")
                draft = await wf_service.create_draft(
                    session, user=user, spec=_single_room_spec()
                )
                agent = await _seed_test_agent(
                    session,
                    user=user,
                    name="pr-reviewer",
                    metadata={
                        "workflow_owner": {
                            "workflow_id": draft.id,
                            "room_key": "reviews",
                            "is_sandbox": True,
                            "workflow_title": draft.title,
                        }
                    },
                )
                agent_id = agent.id
                await session.commit()

                await wf_service.promote(session, workflow_id=draft.id, user=user)
                session.expire_all()
                graduated = await session.get(Agent, agent_id)
                assert graduated is not None
                assert isinstance(graduated.metadata_, dict)
                assert graduated.metadata_["workflow_owner"]["is_sandbox"] is False
