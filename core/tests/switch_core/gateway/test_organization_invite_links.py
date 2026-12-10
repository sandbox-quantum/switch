"""Organization invite links: one link, good for several people, that adds
whoever redeems it to an organization kept in WorkOS as a Member.

Against Postgres, through the real routes, with WorkOS answered in process:
its memberships as the API key reads them, and the memberships Switch
creates with it.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    Invitation,
    OidcIdentity,
    OrganizationAuditEvent,
    OrganizationMember,
    TenantMember,
    User,
)
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.invitation_store import InvitationStore
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.auth import LINKED_ORGANIZATION_REFUSAL
from switch_core.gateway.invite_mail import LinkJoinEmail
from switch_core.gateway.organization_invite_links import (
    NOT_AN_ADMIN_THERE,
    NOT_LINKED,
)
from switch_core.gateway.organization_invite_links import (
    router as invite_links_router,
)
from switch_core.gateway.tenants import (
    LINK_DOMAIN_REFUSAL,
    ORGANIZATION_LINK_ELSEWHERE,
    ORGANIZATION_LINK_MAKER_GONE,
)
from switch_core.organization_invite_link_notices import InviteLinkJoinNotices
from switch_core.organization_mirror import apply_from_directory
from switch_core.workos_directory import (
    INVITATION_PENDING,
    LINK_MAKER_GONE,
    REMOVED_FROM_ORGANIZATION,
    WorkOSDirectory,
)
from tests.switch_core.gateway.test_member_changes_with_workos import (
    API,
    ISSUER,
    WORKOS_ORGANIZATION,
    _linked,
)
from tests.switch_core.gateway.test_organization_routes import (
    _app,
    _client,
    _workspace,
)
from tests.switch_core.test_organization_mirror_apply import (
    _dependencies as _mirror_dependencies,
)

DASHBOARD = "https://rooms.example.test"


class _WorkOS:
    """WorkOS's organization memberships, as the API key lists and creates
    them: (WorkOS user, organization) -> (status, role slug)."""

    def __init__(self) -> None:
        self.memberships: dict[tuple[str, str], tuple[str, str]] = {}
        self.created: list[dict[str, str]] = []
        self.create_fails = False
        # The query strings of the lists, as sent.
        self.listed: list[str] = []
        # Invitations e-mailed: id -> (address, organization, state).
        self.invitations: dict[str, tuple[str, str, str]] = {}
        self.accepted: list[str] = []

    def api(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/user_management/users/"):
            subject = path.removeprefix("/user_management/users/")
            return httpx.Response(
                200,
                json={
                    "id": subject,
                    "email": f"{subject.removeprefix('user_')}@acme.test",
                },
            )
        if path == "/user_management/invitations":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": invitation_id,
                            "email": email,
                            "organization_id": where,
                            "state": state,
                        }
                        for invitation_id, (
                            email,
                            where,
                            state,
                        ) in self.invitations.items()
                        if email == request.url.params["email"]
                        and where == request.url.params["organization_id"]
                    ],
                    "list_metadata": {"after": None},
                },
            )
        if path.startswith("/user_management/invitations/"):
            assert request.method == "POST" and path.endswith("/accept")
            invitation_id = path.split("/")[3]
            email, where, _ = self.invitations[invitation_id]
            self.invitations[invitation_id] = (email, where, "accepted")
            self.accepted.append(invitation_id)
            who = f"user_{email.split('@')[0]}"
            _, role = self.memberships[(who, where)]
            self.memberships[(who, where)] = ("active", role)
            return httpx.Response(200, json={"id": invitation_id, "state": "accepted"})
        assert path == "/user_management/organization_memberships"
        if request.method == "POST":
            if self.create_fails:
                return httpx.Response(503, json={"message": "Unavailable."})
            body = json.loads(request.content)
            self.created.append(body)
            self.memberships[(body["user_id"], body["organization_id"])] = (
                "active",
                body["role_slug"],
            )
            return httpx.Response(201, json={"id": "om_new", **body})
        self.listed.append(request.url.query.decode())
        subject = request.url.params["user_id"]
        organization = request.url.params.get("organization_id")
        # As WorkOS lists them: active ones only, unless `statuses` (which
        # may repeat) asks for others.
        statuses = request.url.params.get_list("statuses") or ["active"]
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": f"om_{who}",
                        "user_id": who,
                        "organization_id": where,
                        "role": {"slug": role},
                        "status": status,
                    }
                    for (who, where), (status, role) in self.memberships.items()
                    if who == subject
                    and organization in (None, where)
                    and status in statuses
                ],
                "list_metadata": {"after": None},
            },
        )


class _Mailer:
    def __init__(self) -> None:
        self.sent: list[LinkJoinEmail] = []

    async def send_link_join(self, email: LinkJoinEmail) -> None:
        self.sent.append(email)


def _with(
    session_factory: async_sessionmaker[AsyncSession],
    workos: _WorkOS,
    mailer: _Mailer | None,
) -> FastAPI:
    # A WorkOS-linked organization's server, on Switch Cloud: the one kind of
    # server that asks for a confirmed address (`require_verified_email`).
    app = _app(session_factory, deployment_kind="switch_cloud")
    app.include_router(invite_links_router)
    directory = WorkOSDirectory(
        httpx.AsyncClient(transport=httpx.MockTransport(workos.api)),
        "workos-api-key-placeholder",
        API,
        ISSUER,
        None,
    )
    app.dependency_overrides[gw_deps.get_organization_directory] = lambda: directory
    app.dependency_overrides[gw_deps.get_invitation_store] = lambda: InvitationStore()
    app.dependency_overrides[gw_deps.get_invite_link_join_notices] = lambda: (
        InviteLinkJoinNotices(session_factory, mailer, DASHBOARD)
    )
    return app


async def _organization(
    session_factory: async_sessionmaker[AsyncSession], workos: _WorkOS
) -> tuple[str, str, str]:
    """A linked organization whose one workspace `ada` administers, listed in
    WorkOS as its `org_admin`. Returns (ada, tenant, organization)."""
    ada = f"ada-{uuid.uuid4().hex[:8]}"
    tenant_id, organization_id = await _linked(
        session_factory, {ada: ("admin", "org_admin")}
    )
    workos.memberships[(f"user_{ada}", WORKOS_ORGANIZATION)] = ("active", "org_admin")
    return ada, tenant_id, organization_id


async def _person(
    session_factory: async_sessionmaker[AsyncSession],
    domain: str = "acme.test",
    verified: bool = True,
) -> str:
    """Someone signed in through WorkOS, in no organization yet."""
    user_id = f"bea-{uuid.uuid4().hex[:8]}"
    async with session_factory() as session:
        session.add(
            User(
                id=user_id,
                name=user_id,
                email=f"{user_id}@{domain}",
                role="user",
                email_verified_at=datetime.now(UTC) if verified else None,
            )
        )
        await session.flush()
        session.add(OidcIdentity(user_id=user_id, iss=ISSUER, sub=f"user_{user_id}"))
        await session.commit()
    return user_id


async def _make_link(
    app: FastAPI, ada: str, tenant_id: str, **body: object
) -> dict[str, object]:
    async with _client(app, ada, tenant_id) as client:
        made = await client.post("/organizations/current/invitation-links", json=body)
    assert made.status_code == 201, made.text
    return made.json()


async def _accept(app: FastAPI, user_id: str, token: object) -> httpx.Response:
    async with _client(app, user_id, None) as client:
        return await client.post("/invitations/accept", json={"token": token})


async def _uses_left(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str, link_id: object
) -> int:
    async with tenant_session(session_factory, tenant_id) as session:
        invitation = await session.get(Invitation, link_id)
    assert invitation is not None
    return invitation.uses_remaining


async def _in_organization(
    session_factory: async_sessionmaker[AsyncSession],
    organization_id: str,
    user_id: str,
) -> str | None:
    async with session_factory() as session:
        member = await session.get(OrganizationMember, (organization_id, user_id))
    return None if member is None else member.role


async def _organization_actions(
    session_factory: async_sessionmaker[AsyncSession], organization_id: str
) -> list[str]:
    async with session_factory() as session:
        return list(
            (
                await session.scalars(
                    select(OrganizationAuditEvent.action)
                    .where(OrganizationAuditEvent.organization_id == organization_id)
                    .order_by(OrganizationAuditEvent.occurred_at)
                )
            ).all()
        )


class TestMakingALink:
    async def test_an_org_admin_makes_lists_and_revokes_one(
        self, session_factory
    ) -> None:
        workos = _WorkOS()
        ada, tenant_id, organization_id = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)

        made = await _make_link(
            app,
            ada,
            tenant_id,
            uses_remaining=5,
            expires_in_hours=48,
            allowed_domains=["@Acme.test", "acme.test", "partner.test"],
        )
        assert isinstance(made["token"], str) and made["token"]
        assert made["uses_remaining"] == 5
        assert made["allowed_domains"] == ["acme.test", "partner.test"]
        assert made["created_by_name"] == ada

        async with _client(app, ada, tenant_id) as client:
            listed = await client.get("/organizations/current/invitation-links")
            revoked = await client.delete(
                f"/organizations/current/invitation-links/{made['id']}"
            )
            again = await client.delete(
                f"/organizations/current/invitation-links/{made['id']}"
            )
            after = await client.get("/organizations/current/invitation-links")

        assert [link["id"] for link in listed.json()] == [made["id"]]
        assert "token" not in listed.json()[0]
        assert revoked.status_code == 204
        assert again.status_code == 409
        assert after.json()[0]["revoked_at"] is not None
        assert await _organization_actions(session_factory, organization_id) == [
            "organization.invite_link_created",
            "organization.invite_link_revoked",
        ]

    async def test_it_is_refused_where_workos_no_longer_lists_them_as_admin(
        self, session_factory
    ) -> None:
        workos = _WorkOS()
        ada, tenant_id, _ = await _organization(session_factory, workos)
        workos.memberships[(f"user_{ada}", WORKOS_ORGANIZATION)] = ("active", "viewer")
        app = _with(session_factory, workos, None)

        async with _client(app, ada, tenant_id) as client:
            made = await client.post("/organizations/current/invitation-links", json={})

        assert made.status_code == 403
        assert made.json()["detail"] == NOT_AN_ADMIN_THERE

    async def test_a_member_cannot_make_one(self, session_factory) -> None:
        workos = _WorkOS()
        tenant_id, _ = await _linked(
            session_factory,
            {"cy-admin": ("admin", "org_admin"), "cy": ("member", "member")},
        )
        app = _with(session_factory, workos, None)

        async with _client(app, "cy", tenant_id) as client:
            made = await client.post("/organizations/current/invitation-links", json={})

        assert made.status_code == 403

    async def test_an_organization_kept_here_makes_workspace_links_instead(
        self, session_factory
    ) -> None:
        tenant_id = await _workspace(session_factory, {"dee": ("admin", "org_admin")})
        app = _with(session_factory, _WorkOS(), None)

        async with _client(app, "dee", tenant_id) as client:
            made = await client.post("/organizations/current/invitation-links", json={})

        assert made.status_code == 409
        assert made.json()["detail"] == NOT_LINKED

    @pytest.mark.parametrize(
        ("body", "status"),
        [
            ({"allowed_domains": ["gmail.com"]}, 422),
            ({"allowed_domains": ["not a domain"]}, 422),
            ({"allowed_domains": ["nodot"]}, 422),
            ({"uses_remaining": 51}, 422),
            ({"expires_in_hours": 24 * 31}, 422),
            ({"allowed_domains": [f"d{n}.test" for n in range(11)]}, 422),
        ],
    )
    async def test_what_it_may_be_is_bounded(
        self, session_factory, body: dict[str, object], status: int
    ) -> None:
        workos = _WorkOS()
        ada, tenant_id, _ = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)

        async with _client(app, ada, tenant_id) as client:
            made = await client.post(
                "/organizations/current/invitation-links", json=body
            )

        assert made.status_code == status, made.text


class TestRedeemingALink:
    async def test_it_adds_them_in_workos_as_a_member_and_tells_the_admins(
        self, session_factory
    ) -> None:
        workos = _WorkOS()
        mailer = _Mailer()
        ada, tenant_id, organization_id = await _organization(session_factory, workos)
        app = _with(session_factory, workos, mailer)
        made = await _make_link(app, ada, tenant_id, uses_remaining=3)
        bea = await _person(session_factory)

        async with _client(app, bea, None) as client:
            preview = await client.post(
                "/invitations/preview", json={"token": made["token"]}
            )
            accepted = await client.post(
                "/invitations/accept", json={"token": made["token"]}
            )

        assert preview.status_code == 200, preview.text
        assert preview.json()["role"] == "member"
        assert preview.json()["joins_organization"] is True
        assert accepted.status_code == 200, accepted.text
        assert workos.created == [
            {
                "user_id": f"user_{bea}",
                "organization_id": WORKOS_ORGANIZATION,
                "role_slug": "viewer",
            }
        ]
        assert await _in_organization(session_factory, organization_id, bea) == "member"
        async with tenant_session(session_factory, tenant_id) as session:
            member = await session.get(TenantMember, (tenant_id, bea))
        assert member is not None and member.role == "member"
        assert await _uses_left(session_factory, tenant_id, made["id"]) == 2
        assert "organization.member_joined_by_link" in await _organization_actions(
            session_factory, organization_id
        )
        [email] = mailer.sent
        assert email.to == f"{ada}@example.invalid"
        assert bea in email.joiner and ada in email.maker
        assert email.uses_remaining == 2
        assert email.users_link == f"{DASHBOARD}/settings/org/users"

    async def test_opening_it_again_spends_and_sends_nothing(
        self, session_factory
    ) -> None:
        workos = _WorkOS()
        mailer = _Mailer()
        ada, tenant_id, _ = await _organization(session_factory, workos)
        app = _with(session_factory, workos, mailer)
        made = await _make_link(app, ada, tenant_id, uses_remaining=3)
        bea = await _person(session_factory)

        assert (await _accept(app, bea, made["token"])).status_code == 200
        again = await _accept(app, bea, made["token"])

        assert again.status_code == 200
        assert again.json()["already_member"] is True
        assert await _uses_left(session_factory, tenant_id, made["id"]) == 2
        assert len(mailer.sent) == 1
        assert len(workos.created) == 1

    async def test_a_join_without_a_relay_still_joins(self, session_factory) -> None:
        workos = _WorkOS()
        ada, tenant_id, organization_id = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)
        made = await _make_link(app, ada, tenant_id)
        bea = await _person(session_factory)

        assert (await _accept(app, bea, made["token"])).status_code == 200
        assert await _in_organization(session_factory, organization_id, bea) == "member"

    async def test_an_address_outside_its_domains_is_refused(
        self, session_factory
    ) -> None:
        workos = _WorkOS()
        ada, tenant_id, organization_id = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)
        made = await _make_link(app, ada, tenant_id, allowed_domains=["acme.test"])
        outsider = await _person(session_factory, domain="elsewhere.test")
        insider = await _person(session_factory, domain="ACME.test")

        refused = await _accept(app, outsider, made["token"])
        let_in = await _accept(app, insider, made["token"])

        assert refused.status_code == 403
        assert refused.json()["detail"] == LINK_DOMAIN_REFUSAL
        assert let_in.status_code == 200, let_in.text
        assert (
            await _in_organization(session_factory, organization_id, outsider) is None
        )

    async def test_an_unconfirmed_address_is_refused(self, session_factory) -> None:
        workos = _WorkOS()
        ada, tenant_id, _ = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)
        made = await _make_link(app, ada, tenant_id)
        bea = await _person(session_factory, verified=False)

        refused = await _accept(app, bea, made["token"])

        assert refused.status_code == 403
        assert workos.created == []

    async def test_someone_the_organization_removed_is_refused(
        self, session_factory
    ) -> None:
        workos = _WorkOS()
        ada, tenant_id, organization_id = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)
        made = await _make_link(app, ada, tenant_id, uses_remaining=2)
        bea = await _person(session_factory)
        workos.memberships[(f"user_{bea}", WORKOS_ORGANIZATION)] = (
            "inactive",
            "viewer",
        )

        refused = await _accept(app, bea, made["token"])

        assert refused.status_code >= 400
        assert REMOVED_FROM_ORGANIZATION in refused.text
        assert workos.created == []
        assert await _uses_left(session_factory, tenant_id, made["id"]) == 2
        assert await _in_organization(session_factory, organization_id, bea) is None

    async def test_an_invitation_e_mailed_to_them_too_is_accepted_for_them(
        self, session_factory
    ) -> None:
        """Someone invited by e-mail and handed a link as well gets in by
        either: the link accepts the invitation their pending membership
        belongs to, and makes no second membership."""
        workos = _WorkOS()
        ada, tenant_id, organization_id = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)
        made = await _make_link(app, ada, tenant_id, uses_remaining=2)
        bea = await _person(session_factory)
        workos.memberships[(f"user_{bea}", WORKOS_ORGANIZATION)] = (
            "pending",
            "viewer",
        )
        workos.invitations = {
            "inv_spent": (f"{bea}@acme.test", WORKOS_ORGANIZATION, "expired"),
            "inv_open": (f"{bea}@acme.test", WORKOS_ORGANIZATION, "pending"),
        }

        joined = await _accept(app, bea, made["token"])

        assert joined.status_code == 200, joined.text
        assert workos.accepted == ["inv_open"]
        assert workos.created == []
        assert workos.memberships[(f"user_{bea}", WORKOS_ORGANIZATION)] == (
            "active",
            "viewer",
        )
        assert await _in_organization(session_factory, organization_id, bea) == "member"
        assert await _uses_left(session_factory, tenant_id, made["id"]) == 1

    async def test_a_pending_membership_with_no_open_invitation_is_refused(
        self, session_factory
    ) -> None:
        workos = _WorkOS()
        ada, tenant_id, organization_id = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)
        made = await _make_link(app, ada, tenant_id, uses_remaining=2)
        bea = await _person(session_factory)
        workos.memberships[(f"user_{bea}", WORKOS_ORGANIZATION)] = (
            "pending",
            "viewer",
        )
        workos.invitations = {
            "inv_spent": (f"{bea}@acme.test", WORKOS_ORGANIZATION, "expired"),
        }

        refused = await _accept(app, bea, made["token"])

        assert refused.status_code >= 400
        assert INVITATION_PENDING in refused.text
        assert workos.accepted == [] and workos.created == []
        assert await _uses_left(session_factory, tenant_id, made["id"]) == 2
        assert await _in_organization(session_factory, organization_id, bea) is None

    async def test_it_asks_workos_for_memberships_in_every_status(
        self, session_factory
    ) -> None:
        """WorkOS lists active memberships only unless asked for others, and
        reads `statuses` repeated, as its own clients send it; an inactive
        membership missed here would be reactivated by the create."""
        workos = _WorkOS()
        ada, tenant_id, _ = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)
        made = await _make_link(app, ada, tenant_id)
        bea = await _person(session_factory)

        joined = await _accept(app, bea, made["token"])

        assert joined.status_code == 200, joined.text
        [joiner_query] = [q for q in workos.listed if f"user_id=user_{bea}" in q]
        assert "statuses=active&statuses=inactive&statuses=pending" in joiner_query, (
            joiner_query
        )
        assert f"organization_id={WORKOS_ORGANIZATION}" in joiner_query

    async def test_a_maker_workos_has_demoted_since_is_refused(
        self, session_factory
    ) -> None:
        workos = _WorkOS()
        ada, tenant_id, _ = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)
        made = await _make_link(app, ada, tenant_id)
        workos.memberships[(f"user_{ada}", WORKOS_ORGANIZATION)] = ("active", "viewer")
        bea = await _person(session_factory)

        refused = await _accept(app, bea, made["token"])

        assert LINK_MAKER_GONE in refused.text
        assert workos.created == []

    async def test_a_maker_switch_has_demoted_since_is_refused(
        self, session_factory
    ) -> None:
        workos = _WorkOS()
        ada, tenant_id, organization_id = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)
        made = await _make_link(app, ada, tenant_id)
        async with session_factory() as session:
            member = await session.get(OrganizationMember, (organization_id, ada))
            assert member is not None
            member.role = "member"
            await session.commit()
        bea = await _person(session_factory)

        refused = await _accept(app, bea, made["token"])

        assert refused.status_code == 403
        assert refused.json()["detail"] == ORGANIZATION_LINK_MAKER_GONE

    async def test_workos_failing_takes_nothing_and_spends_nothing(
        self, session_factory
    ) -> None:
        workos = _WorkOS()
        ada, tenant_id, organization_id = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)
        made = await _make_link(app, ada, tenant_id, uses_remaining=1)
        bea = await _person(session_factory)
        workos.create_fails = True

        failed = await _accept(app, bea, made["token"])

        assert failed.status_code >= 500 or failed.status_code == 503, failed.text
        assert await _uses_left(session_factory, tenant_id, made["id"]) == 1
        assert await _in_organization(session_factory, organization_id, bea) is None
        async with tenant_session(session_factory, tenant_id) as session:
            assert await session.get(TenantMember, (tenant_id, bea)) is None

    async def test_a_workspace_link_from_before_the_link_is_still_refused(
        self, session_factory
    ) -> None:
        workos = _WorkOS()
        ada, tenant_id, _ = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)
        async with tenant_session(session_factory, tenant_id) as session:
            _, token = await InvitationStore().create(
                session,
                role="member",
                email=None,
                expires_at=datetime.now(UTC) + timedelta(days=1),
                uses_remaining=5,
                created_by=ada,
            )
            await session.commit()
        bea = await _person(session_factory)

        refused = await _accept(app, bea, token)

        assert refused.status_code == 409
        assert refused.json()["detail"] == LINKED_ORGANIZATION_REFUSAL
        assert workos.created == []

    async def test_its_last_use_goes_to_one_of_two_at_once(
        self, session_factory
    ) -> None:
        workos = _WorkOS()
        ada, tenant_id, organization_id = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)
        made = await _make_link(app, ada, tenant_id, uses_remaining=1)
        bea = await _person(session_factory)
        cid = await _person(session_factory)

        answers = await asyncio.gather(
            _accept(app, bea, made["token"]), _accept(app, cid, made["token"])
        )

        assert sorted(answer.status_code for answer in answers)[0] == 200
        assert [answer.status_code for answer in answers].count(200) == 1
        assert await _uses_left(session_factory, tenant_id, made["id"]) == 0
        joined = [
            await _in_organization(session_factory, organization_id, who)
            for who in (bea, cid)
        ]
        assert joined.count("member") == 1


class TestTheWorkspaceRoutes:
    async def test_they_neither_list_nor_revoke_an_organization_link(
        self, session_factory
    ) -> None:
        workos = _WorkOS()
        ada, tenant_id, organization_id = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)
        made = await _make_link(app, ada, tenant_id)

        async with _client(app, ada, tenant_id) as client:
            listed = await client.get(f"/tenants/{tenant_id}/invitations")
            revoked = await client.delete(
                f"/tenants/{tenant_id}/invitations/{made['id']}"
            )

        assert listed.status_code == 200, listed.text
        assert made["id"] not in [i["id"] for i in listed.json()]
        assert revoked.status_code == 409
        assert revoked.json()["detail"] == ORGANIZATION_LINK_ELSEWHERE
        async with tenant_session(session_factory, tenant_id) as session:
            link = await session.get(Invitation, made["id"])
        assert link is not None and link.revoked_at is None
        assert await _organization_actions(session_factory, organization_id) == [
            "organization.invite_link_created"
        ]


class TestWhenTheMakerStopsBeingOrgAdmin:
    async def test_workos_demoting_them_revokes_their_links_though_they_stay_workspace_admin(
        self, session_factory
    ) -> None:
        workos = _WorkOS()
        ada, tenant_id, organization_id = await _organization(session_factory, workos)
        app = _with(session_factory, workos, None)
        made = await _make_link(app, ada, tenant_id)
        async with tenant_session(session_factory, tenant_id) as session:
            membership = await session.get(TenantMember, (tenant_id, ada))
        assert membership is not None and membership.role == "admin"

        await apply_from_directory(
            session_factory,
            _mirror_dependencies(session_factory),
            organization_id=organization_id,
            workos_organization_id=WORKOS_ORGANIZATION,
            user_id=ada,
            wanted="member",
            source="directory_event",
        )

        async with tenant_session(session_factory, tenant_id) as session:
            link = await session.get(Invitation, made["id"])
            still = await session.get(TenantMember, (tenant_id, ada))
        assert link is not None and link.revoked_at is not None
        assert still is not None and still.role == "admin"
        assert "organization.invite_link_revoked" in await _organization_actions(
            session_factory, organization_id
        )
        bea = await _person(session_factory)
        refused = await _accept(app, bea, made["token"])
        assert refused.status_code == 403
        assert workos.created == []
