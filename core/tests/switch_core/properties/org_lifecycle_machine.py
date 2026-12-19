"""A Hypothesis state machine over organization and workspace membership lifecycle.

Two organizations (`org_a`, `org_b`), four people (`alice`, `bob`, `carol`,
`dave`), dynamic workspaces, and single-use workspace invitations — all driven
through the real gateway HTTP routes (`organizations.py`,
`organization_workspaces.py`, `tenants.py`) against real Postgres.

After every step, the database rows (`organization_members`, `tenant_members`)
and HTTP member listings must match the model:
- Every organization always keeps at least one `org_admin`.
- Every workspace keeps at least one `admin` while non-empty.
- Every workspace member belongs to that workspace's organization.
- Demoting or removing an admin revokes invitations they created.
- Single-use invitations cannot be reused, accept only the addressed email when
  bound, and never elevate a joiner to `org_admin`.
- No caller can list or mutate another organization's workspaces or members.
"""

from __future__ import annotations

import asyncio
import secrets
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import AsyncMock

import httpx
import hypothesis.strategies as st
from fastapi import FastAPI
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.connections.broker import ServiceBroker
from switch_core.connections.loader import CATALOG
from switch_core.connections.sign_in_flows import SignInFlows
from switch_core.db.models import (
    Invitation,
    Organization,
    OrganizationMember,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.api_key_store import ApiKeyStore
from switch_core.db.stores.invitation_store import InvitationStore
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.room_store import RoomStore
from switch_core.db.stores.service_connection_store import ServiceConnectionStore
from switch_core.db.stores.tenant_store import TenantStore
from switch_core.db.stores.user_store import UserStore
from switch_core.db.stores.workspace_service_store import WorkspaceServiceStore
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.auth import create_jwt
from switch_core.gateway.identity_sessions import IdentitySessions
from switch_core.gateway.organization_workspaces import (
    router as organization_workspaces_router,
)
from switch_core.gateway.organizations import router as organizations_router
from switch_core.gateway.tenants import router as tenants_router
from switch_core.keys import Keyring
from switch_core.organization_admin_notices import OrganizationAdminNotices
from switch_core.organization_directory import LocalDirectory
from switch_core.organization_invite_link_notices import InviteLinkJoinNotices
from switch_core.tenant_context import tenant_scope
from tests.conftest import restricted_role

ORGS = ("org_a", "org_b")
PEOPLE = ("alice", "bob", "carol", "dave")
ROLES = ("member", "admin")
ORG_ROLES = ("member", "org_admin")
MAX_WORKSPACES_PER_ORG = 2

_KEYRING = Keyring.parse(
    "test:" + "org-lifecycle-machine-secret-" + "0" * 32, legacy_secret=None
)

COVERAGE: Counter[str] = Counter()
SHOULD_REACH = (
    "created workspace",
    "archived and restored workspace",
    "promoted org_admin",
    "refused demoting last org_admin",
    "demoted org_admin",
    "refused removing last org_admin",
    "removed org member",
    "left organization",
    "refused last org_admin leaving",
    "added org member to workspace",
    "refused adding outsider to workspace",
    "changed workspace role",
    "refused demoting last workspace admin",
    "removed workspace member",
    "accepted invitation",
    "refused reusing invitation",
    "refused wrong-email invitation",
    "refused revoked invitation",
    "maker demotion revoked invitation",
    "refused cross-org mutation",
)


@dataclass
class TrackedInvitation:
    inv_id: str
    token: str
    ws_id: str
    org_id: str
    maker: str
    role: str
    email: str | None
    status: str = "pending"  # pending | accepted | revoked | revoked_by_maker_demotion


class _FakeClientLifecycle:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def create_tenant(self, name: str, slug: str, organization_id: str) -> Tenant:
        tenant = Tenant(
            id=str(uuid.uuid4()),
            name=name,
            slug=slug,
            organization_id=organization_id,
        )
        async with tenant_session(self._session_factory, tenant.id) as session:
            await TenantStore().create(session, tenant)
            await session.commit()
        return tenant


def _build_app(session_factory: async_sessionmaker[AsyncSession]) -> FastAPI:
    async def _session_dep():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    app.include_router(organizations_router)
    app.include_router(organization_workspaces_router)
    app.include_router(tenants_router)
    app.dependency_overrides[gw_deps.get_session] = _session_dep
    app.dependency_overrides[gw_deps.get_system_session] = _session_dep
    app.dependency_overrides[gw_deps.get_session_factory] = lambda: session_factory
    app.dependency_overrides[gw_deps.get_user_store] = lambda: UserStore()
    app.dependency_overrides[gw_deps.get_invitation_store] = lambda: InvitationStore()
    app.dependency_overrides[gw_deps.get_invite_mailer] = lambda: None
    app.dependency_overrides[gw_deps.get_organization_directory] = lambda: (
        LocalDirectory()
    )
    app.dependency_overrides[gw_deps.get_organization_store] = lambda: (
        OrganizationStore()
    )
    app.dependency_overrides[gw_deps.get_client_lifecycle] = lambda: (
        _FakeClientLifecycle(session_factory)
    )
    app.dependency_overrides[gw_deps.get_agent_store] = lambda: AgentStore()
    app.dependency_overrides[gw_deps.get_room_store] = lambda: RoomStore()
    app.dependency_overrides[gw_deps.get_api_key_store] = lambda: ApiKeyStore()
    app.dependency_overrides[gw_deps.get_organization_admin_notices] = lambda: (
        OrganizationAdminNotices(
            session_factory, None, "https://dashboard.example.invalid"
        )
    )
    app.dependency_overrides[gw_deps.get_invite_link_join_notices] = lambda: (
        InviteLinkJoinNotices(
            session_factory, None, "https://dashboard.example.invalid"
        )
    )
    app.dependency_overrides[gw_deps.get_protocol] = lambda: SimpleNamespace(
        api_key_cache=SimpleNamespace(invalidate=lambda key_hash: None)
    )
    app.state.sign_in_flows = SignInFlows(session_factory, _KEYRING)
    app.state.identity_sessions = IdentitySessions(session_factory, None, _KEYRING)
    app.state.service_broker = ServiceBroker(
        session_factory=session_factory,
        keyring=_KEYRING,
        catalog=CATALOG,
        adapters={},
        organization_apps=None,
        disabled={},
        store=ServiceConnectionStore(),
        token_retention=timedelta(days=30),
        workspace_services=WorkspaceServiceStore(),
        workspace_gate=False,
        public_url=None,
        allow_non_expiring_keys=False,
    )
    app.dependency_overrides[gw_deps.get_config] = lambda: SimpleNamespace(
        keyring=_KEYRING,
        gateway_cookie_secure=False,
        gateway_tenant_choice_enabled=False,
        gateway_signup_mode="open",
        gateway_max_workspaces_per_user=10,
        organizations_created_in_directory=False,
        trust_app_url="https://app.switchagents.ai",
        one_organization_one_workspace=False,
        hosted_agents_enabled=False,
        deployment_kind="switch_cloud",
        public_url="https://app.switchagents.ai",
    )
    app.state.hosted_controller_settings = None
    app.state.workspace_archive = SimpleNamespace(
        closed=AsyncMock(),
        reopened=AsyncMock(),
    )
    return app


class OrgLifecycleMachine(RuleBasedStateMachine):
    url: ClassVar[str]

    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self._role: Any = None
        try:
            self._set_up()
        except BaseException:
            self._release()
            raise

    def _set_up(self) -> None:
        self._role = restricted_role(self.url)
        self.rls = self.run(self._role.__aenter__())
        self.factory = self.rls.owner
        self.app = _build_app(self.rls.restricted)
        self.org_ids: dict[str, str] = {}
        self.ws_org: dict[str, str] = {}
        self.ws_archived: dict[str, bool] = {}
        self.org_members: dict[str, dict[str, str]] = {o: {} for o in ORGS}
        self.ws_members: dict[str, dict[str, str]] = {}
        self.invitations: list[TrackedInvitation] = []
        self._ws_seq = 0
        self.run(self._seed())

    async def _seed(self) -> None:
        org_a_id = f"org-a-{uuid.uuid4().hex[:8]}"
        org_b_id = f"org-b-{uuid.uuid4().hex[:8]}"
        ws_a1_id = f"ws-a1-{uuid.uuid4().hex[:8]}"
        ws_b1_id = f"ws-b1-{uuid.uuid4().hex[:8]}"
        self.org_ids = {"org_a": org_a_id, "org_b": org_b_id}
        self.ws_org = {ws_a1_id: "org_a", ws_b1_id: "org_b"}
        self.ws_archived = {ws_a1_id: False, ws_b1_id: False}

        async with self.factory() as session:
            session.add(Organization(id=org_a_id, slug=org_a_id, name="Acme"))
            session.add(Organization(id=org_b_id, slug=org_b_id, name="Beta"))
            await session.flush()
            session.add(
                Tenant(
                    id=ws_a1_id,
                    slug=ws_a1_id,
                    name="Acme Main",
                    organization_id=org_a_id,
                )
            )
            session.add(
                Tenant(
                    id=ws_b1_id,
                    slug=ws_b1_id,
                    name="Beta Main",
                    organization_id=org_b_id,
                )
            )
            for person in PEOPLE:
                session.add(
                    User(
                        id=person,
                        name=person,
                        email=f"{person}@example.invalid",
                        email_verified_at=datetime.now(UTC),
                        role="user",
                    )
                )
            await session.flush()
            # org_a: alice (org_admin, ws admin), bob (member, ws member)
            session.add(
                OrganizationMember(
                    organization_id=org_a_id, user_id="alice", role="org_admin"
                )
            )
            session.add(
                OrganizationMember(
                    organization_id=org_a_id, user_id="bob", role="member"
                )
            )
            session.add(TenantMember(tenant_id=ws_a1_id, user_id="alice", role="admin"))
            session.add(TenantMember(tenant_id=ws_a1_id, user_id="bob", role="member"))
            # org_b: carol (org_admin, ws admin); dave starts outside all orgs
            session.add(
                OrganizationMember(
                    organization_id=org_b_id, user_id="carol", role="org_admin"
                )
            )
            session.add(TenantMember(tenant_id=ws_b1_id, user_id="carol", role="admin"))
            await session.commit()

        self.org_members["org_a"] = {"alice": "org_admin", "bob": "member"}
        self.org_members["org_b"] = {"carol": "org_admin"}
        self.ws_members[ws_a1_id] = {"alice": "admin", "bob": "member"}
        self.ws_members[ws_b1_id] = {"carol": "admin"}

    def run(self, coro: Any) -> Any:
        return self.loop.run_until_complete(coro)

    def _release(self) -> None:
        try:
            if self._role is not None:
                self.loop.run_until_complete(self._role.__aexit__(None, None, None))
                self._role = None
        finally:
            self.loop.close()

    def teardown(self) -> None:
        self._release()

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _org_admins(self, org: str) -> set[str]:
        return {u for u, r in self.org_members[org].items() if r == "org_admin"}

    def _ws_admins(self, ws_id: str) -> set[str]:
        return {u for u, r in self.ws_members[ws_id].items() if r == "admin"}

    def _administers_ws(self, person: str, ws_id: str) -> bool:
        org = self.ws_org[ws_id]
        return (
            self.org_members[org].get(person) == "org_admin"
            or self.ws_members[ws_id].get(person) == "admin"
        )

    def _org_workspaces(self, org: str) -> list[str]:
        return [ws for ws, o in self.ws_org.items() if o == org]

    def _in_any_org_workspace(self, person: str, org: str) -> bool:
        return any(person in self.ws_members[ws] for ws in self._org_workspaces(org))

    def _anchor_ws(
        self, person: str, org: str, *, exclude: str | None = None
    ) -> str | None:
        """Pick a workspace in `org` that `person` can bind their session to."""
        for ws in self._org_workspaces(org):
            if (
                ws != exclude
                and not self.ws_archived[ws]
                and person in self.ws_members[ws]
            ):
                return ws
        if self.org_members[org].get(person) == "org_admin":
            for ws in self._org_workspaces(org):
                if ws != exclude and not self.ws_archived[ws]:
                    return ws
        return None

    def _request(
        self,
        person: str,
        tenant_id: str | None,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
    ) -> httpx.Response:
        async def _do() -> httpx.Response:
            token = create_jwt(
                person,
                f"{person}@example.invalid",
                "user",
                _KEYRING,
                tenant_id,
                session_version=0,
                auth_time=datetime.now(UTC),
                session_id=secrets.token_urlsafe(16),
                identity_session=None,
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app),
                base_url="http://test",
                cookies={"switch_auth": token},
            ) as client:
                with tenant_scope(tenant_id):
                    return await client.request(method, path, json=json)

        return self.run(_do())

    def _revoke_invs_by_maker_in_ws(self, maker: str, ws_id: str) -> None:
        for inv in self.invitations:
            if inv.status == "pending" and inv.maker == maker and inv.ws_id == ws_id:
                inv.status = "revoked_by_maker_demotion"

    def _revoke_invs_by_maker_in_org(
        self, maker: str, org: str, *, only_non_ws_admin: bool = False
    ) -> None:
        for inv in self.invitations:
            if inv.status == "pending" and inv.maker == maker and inv.org_id == org:
                if (
                    only_non_ws_admin
                    and self.ws_members[inv.ws_id].get(maker) == "admin"
                ):
                    continue
                inv.status = "revoked_by_maker_demotion"

    # ── Rules: Workspaces ─────────────────────────────────────────────────────

    @rule(actor=st.sampled_from(PEOPLE), org=st.sampled_from(ORGS))
    def create_workspace(self, actor: str, org: str) -> None:
        anchor = self._anchor_ws(actor, org)
        if anchor is None:
            return
        if len(self._org_workspaces(org)) >= MAX_WORKSPACES_PER_ORG:
            return
        self._ws_seq += 1
        name = f"WS {org} {self._ws_seq}"
        res = self._request(
            actor,
            anchor,
            "POST",
            "/organizations/current/workspaces",
            json={"name": name},
        )
        if self.org_members[org].get(actor) == "org_admin":
            assert res.status_code == 201, res.text
            ws_id = res.json()["id"]
            self.ws_org[ws_id] = org
            self.ws_archived[ws_id] = False
            self.ws_members[ws_id] = {actor: "admin"}
            COVERAGE["created workspace"] += 1
        else:
            assert res.status_code == 403, res.text

    @rule(
        actor=st.sampled_from(PEOPLE),
        org=st.sampled_from(ORGS),
        ws_idx=st.integers(0, 3),
    )
    def archive_or_restore_workspace(self, actor: str, org: str, ws_idx: int) -> None:
        wss = self._org_workspaces(org)
        if len(wss) < 2:
            # Keep the initial workspace live unless there's a second workspace to archive.
            return
        ws_id = wss[ws_idx % len(wss)]
        currently_archived = self.ws_archived[ws_id]
        action = "restore" if currently_archived else "archive"
        # Bind to another active workspace in the org when archiving so we aren't
        # shutting the workspace our own session is bound to.
        anchor = self._anchor_ws(
            actor, org, exclude=None if currently_archived else ws_id
        )
        if anchor is None:
            return
        if not currently_archived:
            active_in_org = [w for w in wss if not self.ws_archived[w]]
            if len(active_in_org) <= 1:
                return
        res = self._request(
            actor, anchor, "POST", f"/organizations/current/workspaces/{ws_id}/{action}"
        )
        if self.org_members[org].get(actor) == "org_admin":
            assert res.status_code == 200, res.text
            self.ws_archived[ws_id] = not currently_archived
            if currently_archived:
                COVERAGE["archived and restored workspace"] += 1
        else:
            assert res.status_code == 403, res.text

    # ── Rules: Organization members ───────────────────────────────────────────

    @rule(
        actor=st.sampled_from(PEOPLE),
        org=st.sampled_from(ORGS),
        subject=st.sampled_from(PEOPLE),
        new_role=st.sampled_from(ORG_ROLES),
    )
    def change_org_role(
        self, actor: str, org: str, subject: str, new_role: str
    ) -> None:
        anchor = self._anchor_ws(actor, org)
        if anchor is None:
            return
        res = self._request(
            actor,
            anchor,
            "PATCH",
            f"/organizations/current/members/{subject}",
            json={"role": new_role},
        )
        if self.org_members[org].get(actor) != "org_admin":
            assert res.status_code == 403, res.text
            return
        if subject not in self.org_members[org]:
            assert res.status_code == 404, res.text
            return
        current_role = self.org_members[org][subject]
        if (
            current_role == "org_admin"
            and new_role == "member"
            and len(self._org_admins(org)) <= 1
        ):
            assert res.status_code == 409, res.text
            COVERAGE["refused demoting last org_admin"] += 1
            return
        assert res.status_code == 200, res.text
        self.org_members[org][subject] = new_role
        if current_role != "org_admin" and new_role == "org_admin":
            COVERAGE["promoted org_admin"] += 1
        elif current_role == "org_admin" and new_role == "member":
            self._revoke_invs_by_maker_in_org(subject, org, only_non_ws_admin=True)
            COVERAGE["demoted org_admin"] += 1

    @rule(
        actor=st.sampled_from(PEOPLE),
        org=st.sampled_from(ORGS),
        subject=st.sampled_from(PEOPLE),
    )
    def remove_org_member(self, actor: str, org: str, subject: str) -> None:
        anchor = self._anchor_ws(actor, org)
        if anchor is None:
            return
        res = self._request(
            actor, anchor, "DELETE", f"/organizations/current/members/{subject}"
        )
        if self.org_members[org].get(actor) != "org_admin":
            assert res.status_code == 403, res.text
            return
        if subject not in self.org_members[org]:
            assert res.status_code == 404, res.text
            return
        if (
            self.org_members[org][subject] == "org_admin"
            and len(self._org_admins(org)) <= 1
        ):
            assert res.status_code == 409, res.text
            COVERAGE["refused removing last org_admin"] += 1
            return
        if self._in_any_org_workspace(subject, org):
            assert res.status_code == 409, res.text
            return
        assert res.status_code == 200, res.text
        del self.org_members[org][subject]
        self._revoke_invs_by_maker_in_org(subject, org)
        COVERAGE["removed org member"] += 1

    @rule(actor=st.sampled_from(PEOPLE), org=st.sampled_from(ORGS))
    def leave_org(self, actor: str, org: str) -> None:
        anchor = self._anchor_ws(actor, org)
        res = self._request(
            actor, anchor, "POST", f"/organizations/{self.org_ids[org]}/leave"
        )
        if actor not in self.org_members[org]:
            assert res.status_code in (403, 404), res.text
            return
        if (
            self.org_members[org][actor] == "org_admin"
            and len(self._org_admins(org)) <= 1
        ):
            assert res.status_code == 409, res.text
            COVERAGE["refused last org_admin leaving"] += 1
            return
        if self._in_any_org_workspace(actor, org):
            assert res.status_code == 409, res.text
            return
        assert res.status_code == 200, res.text
        del self.org_members[org][actor]
        self._revoke_invs_by_maker_in_org(actor, org)
        COVERAGE["left organization"] += 1

    # ── Rules: Workspace members ──────────────────────────────────────────────

    @rule(
        actor=st.sampled_from(PEOPLE),
        org=st.sampled_from(ORGS),
        ws_idx=st.integers(0, 3),
        subject=st.sampled_from(PEOPLE),
        role=st.sampled_from(ROLES),
    )
    def add_org_member_to_workspace(
        self, actor: str, org: str, ws_idx: int, subject: str, role: str
    ) -> None:
        wss = self._org_workspaces(org)
        ws_id = wss[ws_idx % len(wss)]
        anchor = self._anchor_ws(actor, org)
        if anchor is None:
            return
        res = self._request(
            actor,
            anchor,
            "POST",
            f"/organizations/current/workspaces/{ws_id}/members",
            json={"user_id": subject, "role": role},
        )
        if self.org_members[org].get(actor) != "org_admin":
            assert res.status_code == 403, res.text
            return
        if subject not in self.org_members[org]:
            assert res.status_code == 404, res.text
            COVERAGE["refused adding outsider to workspace"] += 1
            return
        if self.ws_archived[ws_id] or subject in self.ws_members[ws_id]:
            assert res.status_code == 409, res.text
            return
        assert res.status_code == 201, res.text
        self.ws_members[ws_id][subject] = role
        COVERAGE["added org member to workspace"] += 1

    @rule(
        actor=st.sampled_from(PEOPLE),
        org=st.sampled_from(ORGS),
        ws_idx=st.integers(0, 3),
        subject=st.sampled_from(PEOPLE),
        new_role=st.sampled_from(ROLES),
    )
    def change_ws_member_role(
        self, actor: str, org: str, ws_idx: int, subject: str, new_role: str
    ) -> None:
        wss = self._org_workspaces(org)
        ws_id = wss[ws_idx % len(wss)]
        if self.ws_archived[ws_id]:
            return
        res = self._request(
            actor,
            ws_id,
            "PATCH",
            f"/tenants/{ws_id}/members/{subject}",
            json={"role": new_role},
        )
        if not self._administers_ws(actor, ws_id):
            assert res.status_code == 403, res.text
            return
        if subject not in self.ws_members[ws_id]:
            assert res.status_code == 404, res.text
            return
        if self.org_members[org].get(subject) == "org_admin":
            assert res.status_code == 409, res.text
            return
        current = self.ws_members[ws_id][subject]
        if (
            current == "admin"
            and new_role != "admin"
            and len(self._ws_admins(ws_id)) <= 1
        ):
            assert res.status_code == 409, res.text
            COVERAGE["refused demoting last workspace admin"] += 1
            return
        assert res.status_code == 200, res.text
        self.ws_members[ws_id][subject] = new_role
        if current == "admin" and new_role != "admin":
            self._revoke_invs_by_maker_in_ws(subject, ws_id)
        COVERAGE["changed workspace role"] += 1

    @rule(
        actor=st.sampled_from(PEOPLE),
        org=st.sampled_from(ORGS),
        ws_idx=st.integers(0, 3),
        subject=st.sampled_from(PEOPLE),
    )
    def remove_ws_member(self, actor: str, org: str, ws_idx: int, subject: str) -> None:
        wss = self._org_workspaces(org)
        ws_id = wss[ws_idx % len(wss)]
        if self.ws_archived[ws_id]:
            return
        res = self._request(
            actor, ws_id, "DELETE", f"/tenants/{ws_id}/members/{subject}"
        )
        if not self._administers_ws(actor, ws_id):
            assert res.status_code == 403, res.text
            return
        if subject not in self.ws_members[ws_id]:
            assert res.status_code == 404, res.text
            return
        if self.org_members[org].get(subject) == "org_admin":
            assert res.status_code == 409, res.text
            return
        if (
            self.ws_members[ws_id][subject] == "admin"
            and len(self._ws_admins(ws_id)) <= 1
        ):
            assert res.status_code == 409, res.text
            return
        assert res.status_code == 200, res.text
        del self.ws_members[ws_id][subject]
        self._revoke_invs_by_maker_in_ws(subject, ws_id)
        COVERAGE["removed workspace member"] += 1

    # ── Rules: Invitations ────────────────────────────────────────────────────

    @rule(
        actor=st.sampled_from(PEOPLE),
        org=st.sampled_from(ORGS),
        ws_idx=st.integers(0, 3),
        role=st.sampled_from(ROLES),
        addressed=st.sampled_from((None, *PEOPLE)),
    )
    def create_invitation(
        self, actor: str, org: str, ws_idx: int, role: str, addressed: str | None
    ) -> None:
        if len(self.invitations) >= 12:
            return
        wss = self._org_workspaces(org)
        ws_id = wss[ws_idx % len(wss)]
        if self.ws_archived[ws_id]:
            return
        email = None if addressed is None else f"{addressed}@example.invalid"
        body: dict[str, Any] = {"role": role, "max_uses": 1}
        if email is not None:
            body["email"] = email
        res = self._request(
            actor, ws_id, "POST", f"/tenants/{ws_id}/invitations", json=body
        )
        if not self._administers_ws(actor, ws_id):
            assert res.status_code == 403, res.text
            return
        assert res.status_code == 201, res.text
        data = res.json()
        self.invitations.append(
            TrackedInvitation(
                inv_id=data["id"],
                token=data["token"],
                ws_id=ws_id,
                org_id=org,
                maker=actor,
                role=role,
                email=email,
            )
        )

    @precondition(lambda self: bool(self.invitations))
    @rule(actor=st.sampled_from(PEOPLE), inv_idx=st.integers(0, 20))
    def revoke_invitation(self, actor: str, inv_idx: int) -> None:
        inv = self.invitations[inv_idx % len(self.invitations)]
        res = self._request(
            actor, inv.ws_id, "DELETE", f"/tenants/{inv.ws_id}/invitations/{inv.inv_id}"
        )
        if not self._administers_ws(actor, inv.ws_id):
            assert res.status_code == 403, res.text
            return
        if inv.status == "pending":
            assert res.status_code in (200, 204), res.text
            inv.status = "revoked"
        else:
            # Already revoked or accepted: idempotent or 404/409
            assert res.status_code in (200, 204, 404, 409), res.text

    @precondition(lambda self: bool(self.invitations))
    @rule(actor=st.sampled_from(PEOPLE), inv_idx=st.integers(0, 20))
    def accept_invitation(self, actor: str, inv_idx: int) -> None:
        inv = self.invitations[inv_idx % len(self.invitations)]
        actor_email = f"{actor}@example.invalid"
        res = self._request(
            actor, None, "POST", "/invitations/accept", json={"token": inv.token}
        )
        if inv.status == "revoked":
            assert res.status_code in (403, 404, 409, 410), res.text
            COVERAGE["refused revoked invitation"] += 1
            return
        if inv.status == "revoked_by_maker_demotion":
            assert res.status_code in (403, 404, 409, 410), res.text
            COVERAGE["maker demotion revoked invitation"] += 1
            return
        if inv.status == "accepted":
            assert res.status_code in (403, 404, 409, 410), res.text
            COVERAGE["refused reusing invitation"] += 1
            return
        # Pending invitation: check maker still administers the workspace.
        if not self._administers_ws(inv.maker, inv.ws_id):
            assert res.status_code in (403, 404, 409, 410), res.text
            inv.status = "revoked_by_maker_demotion"
            COVERAGE["maker demotion revoked invitation"] += 1
            return
        if inv.email is not None and inv.email != actor_email:
            assert res.status_code == 403, res.text
            COVERAGE["refused wrong-email invitation"] += 1
            return
        if self.ws_archived[inv.ws_id]:
            assert res.status_code in (403, 404, 409, 410), res.text
            return

        assert res.status_code == 200, res.text
        body = res.json()
        existing_role = self.ws_members[inv.ws_id].get(actor)
        already_at_or_above = existing_role == "admin" or (
            existing_role == "member" and inv.role == "member"
        )
        if already_at_or_above:
            assert body["already_member"] is True
        else:
            assert body["already_member"] is False
            self.ws_members[inv.ws_id][actor] = inv.role
            # Joining a workspace adds the user to the org as member if not already in it,
            # never elevating them to org_admin.
            if actor not in self.org_members[inv.org_id]:
                self.org_members[inv.org_id][actor] = "member"
            inv.status = "accepted"
            COVERAGE["accepted invitation"] += 1

    # ── Rules: Cross-organization isolation ───────────────────────────────────

    @rule(
        actor=st.sampled_from(PEOPLE),
        org=st.sampled_from(ORGS),
        subject=st.sampled_from(PEOPLE),
    )
    def cross_org_probe(self, actor: str, org: str, subject: str) -> None:
        other = "org_b" if org == "org_a" else "org_a"
        anchor = self._anchor_ws(actor, org)
        if anchor is None or self.org_members[org].get(actor) != "org_admin":
            return
        other_ws = self._org_workspaces(other)[0]
        # An org_admin bound to `org` must never be able to add a member to `other`'s workspace.
        res = self._request(
            actor,
            anchor,
            "POST",
            f"/organizations/current/workspaces/{other_ws}/members",
            json={"user_id": subject, "role": "member"},
        )
        assert res.status_code in (403, 404), res.text
        COVERAGE["refused cross-org mutation"] += 1

    # ── Invariants ────────────────────────────────────────────────────────────

    @invariant()
    def db_and_listings_match_model(self) -> None:
        self.run(self._check_db())
        self._check_listings()

    async def _check_db(self) -> None:
        async with self.factory() as session:
            org_rows = (
                (await session.execute(select(OrganizationMember))).scalars().all()
            )
            ws_rows = (await session.execute(select(TenantMember))).scalars().all()
            inv_rows = {
                row.id: row
                for row in (await session.execute(select(Invitation))).scalars().all()
            }

        id_to_org = {v: k for k, v in self.org_ids.items()}
        actual_orgs: dict[str, dict[str, str]] = {o: {} for o in ORGS}
        for row in org_rows:
            org_key = id_to_org[row.organization_id]
            actual_orgs[org_key][row.user_id] = row.role

        actual_wss: dict[str, dict[str, str]] = {ws: {} for ws in self.ws_org}
        for row in ws_rows:
            actual_wss[row.tenant_id][row.user_id] = row.role

        # 1. Exact DB parity with model.
        assert actual_orgs == self.org_members, (
            f"org_members mismatch: db={actual_orgs} model={self.org_members}"
        )
        assert actual_wss == self.ws_members, (
            f"ws_members mismatch: db={actual_wss} model={self.ws_members}"
        )

        # 2. Every organization always keeps at least one org_admin, and every
        # non-empty workspace keeps at least one workspace admin.
        for org in ORGS:
            admins = [u for u, r in actual_orgs[org].items() if r == "org_admin"]
            assert len(admins) >= 1, f"{org} lost its last org_admin!"
        for ws_id, members in actual_wss.items():
            if members:
                ws_admins = [u for u, r in members.items() if r == "admin"]
                assert len(ws_admins) >= 1, f"workspace {ws_id} lost its last admin!"

        # 3. Every workspace member belongs to that workspace's organization.
        for ws_id, members in actual_wss.items():
            org = self.ws_org[ws_id]
            for user_id in members:
                assert user_id in actual_orgs[org], (
                    f"workspace {ws_id} member {user_id} missing from {org}"
                )

        # 4. Invitation status in DB matches model (revoked_at and uses_remaining).
        for inv in self.invitations:
            row = inv_rows[inv.inv_id]
            if inv.status in ("revoked", "revoked_by_maker_demotion"):
                assert row.revoked_at is not None, (
                    f"invitation {inv.inv_id} should be revoked in DB"
                )
            elif inv.status == "accepted":
                assert row.uses_remaining == 0, (
                    f"single-use invitation {inv.inv_id} still has {row.uses_remaining} uses"
                )
            else:
                assert row.revoked_at is None and row.uses_remaining == 1, (
                    f"pending invitation {inv.inv_id} drifted: revoked={row.revoked_at} uses={row.uses_remaining}"
                )

    def _check_listings(self) -> None:
        for org in ORGS:
            admins = sorted(self._org_admins(org))
            actor = admins[0]
            anchor = self._anchor_ws(actor, org)
            if anchor is None:
                continue
            res = self._request(actor, anchor, "GET", "/organizations/current/members")
            assert res.status_code == 200, res.text
            listed = {m["user_id"]: m["role"] for m in res.json()}
            assert listed == self.org_members[org], (
                f"{org} listing mismatch: http={listed} model={self.org_members[org]}"
            )


def machine_on(postgres_url: str) -> type[OrgLifecycleMachine]:
    class BoundOrgLifecycleMachine(OrgLifecycleMachine):
        url = postgres_url

    return BoundOrgLifecycleMachine
