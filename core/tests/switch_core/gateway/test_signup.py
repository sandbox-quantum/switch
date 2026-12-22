"""Self sign-up, and the cloud machine it starts warming."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from switch_core.box_cluster import box_cluster_on
from switch_core.config import SwitchConfig
from switch_core.db.models import TENANT_ZERO_ID, CloudMachine, TenantMember, User
from switch_core.db.stores.hosted_machine_store import (
    MACHINE_BEING_REMOVED,
    MACHINE_NEEDS_ADMIN,
    MACHINE_NEEDS_ATTENTION,
    MACHINES_FULL,
    workspace_on,
)
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway import auth_routes, hosted_machines
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.auth import decode_jwt, get_current_user, verify_password
from switch_core.gateway.auth_routes import MACHINE_OWNER_STOPPED, _prewarm
from switch_core.gateway.auth_routes import router as auth_router
from switch_core.gateway.dependencies import (
    get_config,
    get_session,
    get_session_factory,
    get_system_session,
    get_user_store,
)
from switch_core.gateway.hosted_machines import MACHINES_DISABLED
from switch_core.gateway.hosted_machines import router as machine_router
from switch_core.gateway.invite_mail import EmailConfirmationEmail
from switch_core.keys import Keyring
from switch_core.plugins.urls import installed_app_urls
from switch_core.providers.hosted import HostedControllerSettings
from switch_core.telemetry.pseudonyms import Pseudonyms
from switch_core.tenant_context import tenant_scope
from tests.switch_core.gateway.login_limit_defaults import LOGIN_LIMIT_DEFAULTS
from tests.switch_core.gateway.test_organization_routes import _app as organization_app
from tests.telemetry_records import recording_telemetry

TEST_KEYRING = Keyring.parse("test:" + "x" * 40, legacy_secret=None)

pytestmark = pytest.mark.no_ambient_tenant

PASSWORD = "correct horse battery"


def _hosted_settings(tenants: list[str] | None) -> HostedControllerSettings:
    """The real settings model, not a stand-in, so a field added to it (the
    account list, say) is there with its default rather than missing."""
    return HostedControllerSettings(
        # None here means every workspace, said explicitly ("*"): with a box
        # cluster, an unset list is nobody.
        allowed_tenant_ids=(["*"] if box_cluster_on() else None)
        if tenants is None
        else tenants,
        allowed_user_ids=["*"] if box_cluster_on() else None,
        token="t" * 32,
        agent_api_endpoint="https://switch.example.com/api/agent",
    )


@pytest.fixture
async def signup_app(session_factory):
    app = FastAPI()
    app.include_router(auth_router)
    app.include_router(machine_router)
    app.state.hosted_controller_settings = _hosted_settings([TENANT_ZERO_ID])
    config = SimpleNamespace(
        gateway_signup_open=True,
        gateway_signup_joins_tenant_zero=True,
        gateway_signup_mode="default_tenant",
        gateway_signup_max_per_hour=20,
        gateway_signup_refused_header=None,
        gateway_password_login_enabled=True,
        gateway_sso_enabled=False,
        gateway_workos_sign_in=False,
        gateway_oidc_provider_label=None,
        gateway_oidc_login_options=[],
        switch_plugins=[],
        hosted_launch_capacity=2,
        hosted_launch_capacity_per_workspace=0,
        hosted_boxes_per_person=0,
        hosted_pool_size=0,
        hosted_provisions_per_minute=5,
        hosted_box_ceiling=50,
        hosted_agents_enabled=True,
        deployment_kind="switch_cloud",
        keyring=TEST_KEYRING,
        gateway_cookie_secure=False,
        **LOGIN_LIMIT_DEFAULTS,
        gateway_allow_account_deletion=False,
        gateway_allow_test_account_reset=False,
        dashboard_base_url="https://switch.example.com",
        gateway_email_confirmations_per_day=500,
    )
    identity: dict[str, User] = {}
    # None: no mail relay. A test sets a `_Mailer` to have links sent.
    mail: dict[str, _Mailer | None] = {"mailer": None}

    async def sessions():
        async with session_factory() as session:
            yield session

    async def scoped_sessions():
        with tenant_scope(TENANT_ZERO_ID):
            async with session_factory() as session:
                yield session

    app.dependency_overrides[get_system_session] = sessions
    app.dependency_overrides[get_session] = scoped_sessions
    app.dependency_overrides[get_session_factory] = lambda: session_factory
    app.dependency_overrides[get_user_store] = UserStore
    app.dependency_overrides[get_config] = lambda: config
    app.dependency_overrides[gw_deps.get_app_urls] = lambda: installed_app_urls(
        session_factory, enabled=True, apps_url=None
    )
    app.dependency_overrides[get_current_user] = lambda: identity["user"]
    app.dependency_overrides[gw_deps.get_email_confirmation_mailer] = lambda: mail[
        "mailer"
    ]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://switch.example.com"
    ) as client:
        yield SimpleNamespace(
            client=client,
            app=app,
            config=config,
            identity=identity,
            factory=session_factory,
            mail=mail,
        )


class _Mailer:
    def __init__(self) -> None:
        self.sent: list[EmailConfirmationEmail] = []

    async def send_email_confirmation(self, email: EmailConfirmationEmail) -> None:
        self.sent.append(email)


async def _signup(app, email: str = "new.person@example.com", **extra):
    return await app.client.post(
        "/auth/signup", json={"email": email, "password": PASSWORD, **extra}
    )


async def _user(app, email: str) -> User:
    async with app.factory() as session:
        user = await session.scalar(select(User).where(User.email == email))
        assert user is not None
        return user


async def _machines(app) -> list[CloudMachine]:
    with tenant_scope(TENANT_ZERO_ID):
        async with app.factory() as session:
            return list(await session.scalars(select(CloudMachine)))


async def _ensure(app, email: str):
    app.identity["user"] = await _user(app, email)
    with tenant_scope(TENANT_ZERO_ID):
        return await app.client.post("/hosted-machines/ensure")


def test_signup_needs_password_login_too():
    def config(**values) -> SwitchConfig:
        return SwitchConfig.model_construct(**values)

    assert config(
        gateway_signup_enabled=True, gateway_password_login_enabled=True
    ).gateway_signup_open
    assert not config(
        gateway_signup_enabled=True, gateway_password_login_enabled=False
    ).gateway_signup_open
    assert not config(
        gateway_signup_enabled=False, gateway_password_login_enabled=True
    ).gateway_signup_open


def test_signup_follows_where_a_first_sign_in_lands():
    """Open in the modes that let a newcomer in on their own: into tenant
    zero, or into no workspace with leave to create one. Console's sign-up
    has no step for creating one, so it is offered only the first."""

    def config(mode: str) -> SwitchConfig:
        return SwitchConfig.model_construct(
            gateway_signup_enabled=True,
            gateway_password_login_enabled=True,
            gateway_signup_mode=mode,
        )

    assert config("default_tenant").gateway_signup_open
    assert config("default_tenant").gateway_signup_joins_tenant_zero
    assert config("open").gateway_signup_open
    assert not config("open").gateway_signup_joins_tenant_zero
    assert not SwitchConfig.model_construct(
        gateway_signup_enabled=False,
        gateway_password_login_enabled=True,
        gateway_signup_mode="open",
    ).gateway_signup_open
    assert not config("invite_only").gateway_signup_open
    assert not config("invite_only").gateway_signup_joins_tenant_zero


OIDC = {
    "gateway_oidc_issuer_url": "https://idp.example.com",
    "gateway_oidc_client_id": "switch",
    "gateway_oidc_client_secret": "placeholder",  # gitleaks:allow
}


def test_signup_is_closed_when_oidc_is_configured():
    assert not SwitchConfig.model_construct(
        gateway_signup_enabled=True, gateway_password_login_enabled=True, **OIDC
    ).gateway_signup_open


async def test_oidc_deployment_refuses_signup(signup_app):
    app = signup_app
    app.app.dependency_overrides[get_config] = lambda: SwitchConfig.model_construct(
        gateway_signup_enabled=True, gateway_password_login_enabled=True, **OIDC
    )
    body = (await app.client.get("/auth/config")).json()
    assert (body["oidc_enabled"], body["signup_enabled"]) == (True, False)
    assert (await _signup(app)).status_code == 403
    async with app.factory() as session:
        assert await session.scalar(select(func.count()).select_from(User)) == 0


async def test_auth_config_reports_signup(signup_app):
    app = signup_app
    assert (await app.client.get("/auth/config")).json()["signup_enabled"] is True
    app.config.gateway_signup_joins_tenant_zero = False
    assert (await app.client.get("/auth/config")).json()["signup_enabled"] is False


async def test_auth_config_says_whether_and_what_kind_of_server_reports(
    signup_app, reported
):
    """Read before anyone signs in: the dashboard sends nothing to a server
    that reports nothing, and Switch Console tells Switch Cloud apart."""
    body = (await signup_app.client.get("/auth/config")).json()
    assert body["telemetry_enabled"] is True
    assert body["deployment_kind"] == signup_app.config.deployment_kind


async def test_a_session_carries_the_persons_telemetry_id(signup_app, reported):
    """So Switch Console reports them under the same one."""
    signed_up = await _signup(signup_app)
    user = await _user(signup_app, "new.person@example.com")
    signup_app.identity["user"] = user
    me = await signup_app.client.get("/auth/me")

    expected = Pseudonyms(bytes(32)).of(user.id).user_id
    assert signed_up.json()["telemetry_user_id"] == expected
    assert me.json()["telemetry_user_id"] == expected


async def test_auth_config_offers_signup_on_the_web_with_cloud_machines(signup_app):
    app = signup_app
    app.config.hosted_agents_enabled = False
    assert (await app.client.get("/auth/config")).json()["web_signup_enabled"] is False
    app.config.hosted_agents_enabled = True
    assert (await app.client.get("/auth/config")).json()["web_signup_enabled"] is True
    app.config.gateway_signup_open = False
    assert (await app.client.get("/auth/config")).json()["web_signup_enabled"] is False


async def test_open_signup_is_offered_on_the_web_alone(signup_app):
    app = signup_app
    app.config.gateway_signup_mode = "open"
    app.config.gateway_signup_joins_tenant_zero = False
    body = (await app.client.get("/auth/config")).json()
    assert (body["signup_enabled"], body["web_signup_enabled"]) == (False, True)


async def test_open_signup_signs_in_an_account_in_no_workspace_that_then_creates_one(
    signup_app,
):
    app = signup_app
    app.config.gateway_signup_mode = "open"
    response = await _signup(app, display_name="Ada Lovelace")
    assert response.status_code == 201, response.text
    assert response.json()["machine"] == {
        "status": "unavailable",
        "reason": auth_routes.MACHINE_AFTER_WORKSPACE,
    }
    user = await _user(app, "new.person@example.com")
    cookie = response.cookies["switch_auth"]
    token = decode_jwt(cookie, TEST_KEYRING)
    assert (token["sub"], token["tenant_id"]) == (user.id, None)
    async with app.factory() as session:
        memberships = await session.scalar(
            select(func.count())
            .select_from(TenantMember)
            .where(TenantMember.user_id == user.id)
        )
    assert memberships == 0
    assert await _machines(app) == []

    workspaces = organization_app(app.factory, signup_mode="open")
    workspaces.dependency_overrides[get_config] = lambda: SimpleNamespace(
        keyring=TEST_KEYRING,
        gateway_cookie_secure=False,
        gateway_tenant_choice_enabled=False,
        gateway_signup_mode="open",
        gateway_max_workspaces_per_user=3,
        one_organization_one_workspace=True,
        organizations_created_in_directory=False,
        trust_app_url="https://app.switchagents.ai",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=workspaces),
        base_url="https://switch.example.com",
        cookies={"switch_auth": cookie},
    ) as client:
        created = await client.post("/organizations", json={"name": "Ada's workspace"})
    assert created.status_code == 201, created.text
    workspace = created.json()["workspace"]
    assert (workspace["name"], workspace["role"]) == ("Ada's workspace", "admin")
    switched = decode_jwt(created.cookies["switch_auth"], TEST_KEYRING)
    assert switched["tenant_id"] == workspace["id"]


async def test_disabled_signup_is_refused(signup_app):
    app = signup_app
    app.config.gateway_signup_open = False
    response = await _signup(app)
    assert response.status_code == 403
    async with app.factory() as session:
        assert await session.scalar(select(func.count()).select_from(User)) == 0


async def test_with_a_warm_pool_a_signup_makes_no_box(signup_app) -> None:
    """With a box cluster and a warm pool, a box is taken from
    the pool, or made, at the person's first start, never at sign-up: the
    answer still says nothing is wrong."""
    app = signup_app
    app.config.hosted_box_provisioning = True
    app.config.hosted_pool_size = 1
    response = await _signup(app, email="new.person@example.com")
    assert response.status_code == 201, response.text
    assert response.json()["machine"] == {"status": "starting", "reason": None}
    assert await _machines(app) == []


async def test_with_no_warm_pool_a_v2_signup_still_warms_a_machine(
    signup_app, monkeypatch
) -> None:
    """With a box cluster and no pool, a sign-up asks for the person's machine as it
    did before the pool."""
    from switch_core.gateway import auth_routes
    from switch_core.gateway.schemas import SignupMachine

    asked: list[str] = []

    async def prewarm(session, factory, user_id, config, settings):  # type: ignore[no-untyped-def]
        asked.append(user_id)
        return SignupMachine(status="starting", reason=None)

    monkeypatch.setattr(auth_routes, "_prewarm", prewarm)
    app = signup_app
    app.config.hosted_box_provisioning = True
    app.config.hosted_pool_size = 0
    response = await _signup(app, email="another.person@example.com")
    assert response.status_code == 201, response.text
    assert len(asked) == 1


async def test_signup_signs_in_a_tenant_zero_member_with_a_warming_machine(
    signup_app,
):
    app = signup_app
    response = await _signup(app, email="  New.Person@Example.com ")
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["email"] == "new.person@example.com"
    assert body["name"] == "new.person"
    assert body["role"] == "user"
    assert body["server"]
    assert body["machine"] == {"status": "starting", "reason": None}

    user = await _user(app, "new.person@example.com")
    assert body["id"] == user.id
    assert verify_password(PASSWORD, user.password_hash)
    token = decode_jwt(response.cookies["switch_auth"], TEST_KEYRING)
    assert token["sub"] == user.id
    async with app.factory() as session:
        member = await session.get(TenantMember, (TENANT_ZERO_ID, user.id))
    assert member is not None

    (machine,) = await _machines(app)
    assert (machine.owner_id, machine.state, machine.desired_state) == (
        user.id,
        "queued",
        "running",
    )
    with tenant_scope(TENANT_ZERO_ID):
        async with app.factory() as session:
            workspace = await workspace_on(session, machine.id)
    assert workspace is not None
    assert (workspace.owner_id, workspace.controller_id) == (user.id, None)

    login = await app.client.post(
        "/auth/login", json={"email": "new.person@example.com", "password": PASSWORD}
    )
    assert login.status_code == 200, login.text


async def test_signup_leaves_the_address_unconfirmed_and_mails_a_link(signup_app):
    mailer = _Mailer()
    signup_app.mail["mailer"] = mailer
    response = await _signup(signup_app, email="new.person@example.com")
    assert response.status_code == 201, response.text
    assert response.json()["email_verified"] is False

    user = await _user(signup_app, "new.person@example.com")
    assert user.email_verified_at is None
    assert user.email_confirmation_sent_at is not None
    (sent,) = mailer.sent
    assert sent.to == "new.person@example.com"
    assert sent.link.startswith("https://switch.example.com/confirm-email#token=")


async def test_signup_succeeds_when_the_server_has_sent_its_links_for_the_day(
    signup_app, caplog
):
    signup_app.config.gateway_email_confirmations_per_day = 1
    mailer = _Mailer()
    signup_app.mail["mailer"] = mailer
    assert (await _signup(signup_app, email="first@example.com")).status_code == 201

    response = await _signup(signup_app, email="second@example.com")

    assert response.status_code == 201, response.text
    assert [sent.to for sent in mailer.sent] == ["first@example.com"]
    user = await _user(signup_app, "second@example.com")
    assert user.email_confirmation_sent_at is None
    assert "GATEWAY_EMAIL_CONFIRMATIONS_PER_DAY" in caplog.text


async def test_signup_without_a_relay_leaves_the_address_unconfirmed(
    signup_app, caplog
):
    response = await _signup(signup_app, email="new.person@example.com")
    assert response.status_code == 201, response.text
    user = await _user(signup_app, "new.person@example.com")
    assert (user.email_verified_at, user.email_confirmation_sent_at) == (None, None)
    assert "no mail relay is configured" in caplog.text


async def test_signup_keeps_a_display_name(signup_app):
    response = await _signup(signup_app, display_name="  Ada Lovelace ")
    assert response.status_code == 201, response.text
    assert response.json()["name"] == "Ada Lovelace"


async def test_duplicate_email_is_a_conflict(signup_app):
    app = signup_app
    assert (await _signup(app)).status_code == 201
    again = await _signup(app, email="NEW.person@example.com")
    assert again.status_code == 409
    assert again.json()["detail"] == "Email already registered"
    assert len(await _machines(app)) == 1


class _NamelessUserStore(UserStore):
    """Writes the user with no name, which `users.name` refuses: an integrity
    failure that is not the email being taken."""

    async def create(self, session, user: User) -> None:
        user.name = None  # type: ignore[assignment]
        await super().create(session, user)


async def test_an_integrity_failure_other_than_the_email_is_not_a_conflict(
    signup_app,
):
    app = signup_app
    app.app.dependency_overrides[get_user_store] = _NamelessUserStore
    with pytest.raises(IntegrityError, match='null value in column "name"'):
        await _signup(app)
    async with app.factory() as session:
        assert await UserStore().get_by_email(session, "new.person@example.com") is None


@pytest.mark.parametrize(
    "payload",
    [
        {"email": "new.person@example.com", "password": "short"},
        {"email": "new.person@example.com", "password": "x" * 73},
        {"email": "not-an-email", "password": PASSWORD},
    ],
)
async def test_weak_password_or_bad_email_is_rejected(signup_app, payload):
    app = signup_app
    response = await app.client.post("/auth/signup", json=payload)
    assert response.status_code == 422
    async with app.factory() as session:
        assert await session.scalar(select(func.count()).select_from(User)) == 0


async def test_signup_succeeds_without_cloud_machines(signup_app, caplog):
    app = signup_app
    app.config.hosted_agents_enabled = False
    response = await _signup(app)
    assert response.status_code == 201, response.text
    assert response.json()["machine"] == {
        "status": "unavailable",
        "reason": MACHINES_DISABLED,
    }
    assert await _machines(app) == []
    assert "has no cloud machine warming" in caplog.text
    await _user(app, "new.person@example.com")


async def test_signup_warms_no_machine_outside_the_allowed_workspaces(signup_app):
    app = signup_app
    app.app.state.hosted_controller_settings = _hosted_settings(["another-tenant"])
    response = await _signup(app)
    assert response.status_code == 201, response.text
    assert response.json()["machine"] == {
        "status": "unavailable",
        "reason": MACHINES_DISABLED,
    }
    assert await _machines(app) == []


async def test_signup_succeeds_when_every_machine_is_in_use(signup_app):
    app = signup_app
    app.config.hosted_launch_capacity = 1
    assert (await _signup(app, email="first@example.com")).status_code == 201
    response = await _signup(app, email="second@example.com")
    assert response.status_code == 201, response.text
    assert response.json()["machine"] == {
        "status": "unavailable",
        "reason": MACHINES_FULL,
    }
    assert len(await _machines(app)) == 1


async def test_ensure_is_idempotent(signup_app):
    app = signup_app
    app.config.hosted_agents_enabled = False
    await _signup(app)
    app.config.hosted_agents_enabled = True
    first = await _ensure(app, "new.person@example.com")
    assert first.status_code == 200, first.text
    second = await _ensure(app, "new.person@example.com")
    assert second.status_code == 200, second.text
    assert first.json()["machine_id"] == second.json()["machine_id"]
    assert first.json()["desired_state"] == "running"
    assert len(await _machines(app)) == 1


async def test_ensure_leaves_an_owner_stopped_machine_stopped(signup_app):
    app = signup_app
    await _signup(app)
    (machine,) = await _machines(app)
    with tenant_scope(TENANT_ZERO_ID):
        async with app.factory() as session:
            row = await session.get(CloudMachine, machine.id)
            assert row is not None
            row.state = "stopped"
            row.desired_state = "stopped"
            row.stop_reason = "owner"
            row.revision = 2
            await session.commit()
    response = await _ensure(app, "new.person@example.com")
    assert response.status_code == 200, response.text
    assert response.json()["machine_id"] == machine.id
    (after,) = await _machines(app)
    assert (after.desired_state, after.stop_reason, after.revision) == (
        "stopped",
        "owner",
        2,
    )


async def _set_machine(app, machine_id: str, **values) -> None:
    with tenant_scope(TENANT_ZERO_ID):
        async with app.factory() as session:
            row = await session.get(CloudMachine, machine_id)
            assert row is not None
            for key, value in values.items():
                setattr(row, key, value)
            await session.commit()


@pytest.mark.parametrize(
    ("values", "reason"),
    [
        (
            {"state": "error", "error": "The instance failed its status checks."},
            MACHINE_NEEDS_ATTENTION,
        ),
        (
            {"state": "error", "error_code": "machine_needs_attention"},
            MACHINE_NEEDS_ADMIN,
        ),
        ({"state": "retained", "desired_state": "deleted"}, MACHINE_BEING_REMOVED),
        ({"state": "error", "desired_state": "deleted"}, MACHINE_BEING_REMOVED),
        ({"state": "deleting", "desired_state": "deleted"}, MACHINE_BEING_REMOVED),
        (
            {
                "state": "error",
                "desired_state": "retained",
                "retain_until": datetime.now(UTC) - timedelta(minutes=1),
            },
            MACHINE_BEING_REMOVED,
        ),
        (
            {
                "state": "error",
                "desired_state": "deleted",
                "error_code": "machine_needs_attention",
            },
            MACHINE_NEEDS_ADMIN,
        ),
        (
            {
                "state": "error",
                "desired_state": "retained",
                "error_code": "machine_needs_attention",
                "retain_until": datetime.now(UTC) - timedelta(minutes=1),
            },
            MACHINE_NEEDS_ADMIN,
        ),
        (
            {"state": "stopped", "desired_state": "stopped", "stop_reason": "owner"},
            MACHINE_OWNER_STOPPED,
        ),
    ],
    ids=[
        "error",
        "error-needs-admin",
        "retained-deleting",
        "error-deleting",
        "deleting",
        "error-released",
        "needs-admin-deleting",
        "needs-admin-released",
        "owner-stopped",
    ],
)
async def test_ensure_returns_an_unclaimable_machine_as_it_is(
    signup_app, values, reason
):
    app = signup_app
    await _signup(app)
    (machine,) = await _machines(app)
    await _set_machine(app, machine.id, revision=2, **values)
    response = await _ensure(app, "new.person@example.com")
    assert response.status_code == 200, response.text
    assert response.json()["machine_id"] == machine.id
    assert (response.json()["state"], response.json()["revision"]) == (
        values["state"],
        2,
    )
    (after,) = await _machines(app)
    assert (after.state, after.desired_state, after.revision) == (
        values["state"],
        values.get("desired_state", "running"),
        2,
    )
    user = await _user(app, "new.person@example.com")
    with tenant_scope(TENANT_ZERO_ID):
        async with app.factory() as session:
            prewarmed = await _prewarm(
                session,
                app.factory,
                user.id,
                app.config,
                app.app.state.hosted_controller_settings,
            )
    assert (prewarmed.status, prewarmed.reason) == ("unavailable", reason)


async def test_ensure_wakes_an_idle_sleeping_machine(signup_app):
    app = signup_app
    await _signup(app)
    (machine,) = await _machines(app)
    with tenant_scope(TENANT_ZERO_ID):
        async with app.factory() as session:
            row = await session.get(CloudMachine, machine.id)
            assert row is not None
            row.state = "stopped"
            row.desired_state = "stopped"
            row.stop_reason = "idle"
            await session.commit()
    response = await _ensure(app, "new.person@example.com")
    assert response.status_code == 200, response.text
    (after,) = await _machines(app)
    assert (after.desired_state, after.stop_reason) == ("running", None)


async def test_ensure_refuses_when_cloud_machines_are_off(signup_app):
    app = signup_app
    await _signup(app)
    app.config.hosted_agents_enabled = False
    response = await _ensure(app, "new.person@example.com")
    assert response.status_code == 503
    assert response.json()["detail"] == MACHINES_DISABLED


async def _user_count(app) -> int:
    async with app.factory() as session:
        return await session.scalar(select(func.count()).select_from(User))


async def test_signup_is_refused_once_the_hourly_cap_is_reached(signup_app, caplog):
    app = signup_app
    app.config.gateway_signup_max_per_hour = 2
    assert (await _signup(app, email="first@example.com")).status_code == 201
    assert (await _signup(app, email="second@example.com")).status_code == 201

    response = await _signup(app, email="third@example.com")
    assert response.status_code == 429, response.text
    assert response.json()["detail"] == (
        "Too many sign-ups in the last hour. Try again later."
    )
    assert 1 <= int(response.headers["Retry-After"]) <= 3600
    assert "2 users created in the last hour (cap 2)" in caplog.text
    async with app.factory() as session:
        assert await UserStore().get_by_email(session, "third@example.com") is None
    assert await _user_count(app) == 2


async def test_signup_cap_counts_a_rolling_hour(signup_app):
    app = signup_app
    app.config.gateway_signup_max_per_hour = 1
    assert (await _signup(app, email="first@example.com")).status_code == 201
    assert (await _signup(app, email="second@example.com")).status_code == 429

    async with app.factory() as session:
        await session.execute(
            text("UPDATE users SET created_at = created_at - interval '61 minutes'")
        )
        await session.commit()

    response = await _signup(app, email="second@example.com")
    assert response.status_code == 201, response.text


async def test_concurrent_signups_cannot_overrun_the_cap(signup_app):
    app = signup_app
    app.config.gateway_signup_max_per_hour = 1
    responses = await asyncio.gather(
        _signup(app, email="first@example.com"),
        _signup(app, email="second@example.com"),
    )
    assert sorted(r.status_code for r in responses) == [201, 429]
    assert await _user_count(app) == 1


async def _signup_from(app, address: str, email: str) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.app, client=(address, 4321)),
        base_url="https://switch.example.com",
    ) as client:
        return await client.post(
            "/auth/signup", json={"email": email, "password": PASSWORD}
        )


async def test_one_address_cannot_spend_everyones_sign_ups(signup_app):
    """The hourly cap is one budget for the whole deployment, so a limit per
    client address stands in front of it: one client's burst leaves the rest
    of the budget to everyone else."""
    app = signup_app
    app.config.gateway_signup_max_per_hour_per_address = 3
    for n in range(3):
        response = await _signup_from(app, "203.0.113.7", f"burst{n}@example.com")
        assert response.status_code == 201, response.text

    refused = await _signup_from(app, "203.0.113.7", "burst3@example.com")
    assert refused.status_code == 429, refused.text
    assert refused.json()["detail"] == (
        "Too many sign-ups from your network. Try again in 60 minutes."
    )
    assert 3590 <= int(refused.headers["Retry-After"]) <= 3600
    newcomer = await _signup_from(app, "198.51.100.9", "newcomer@example.com")
    assert newcomer.status_code == 201, newcomer.text
    assert await _user_count(app) == 4


async def test_the_deployment_wide_cap_still_holds_across_addresses(signup_app):
    app = signup_app
    app.config.gateway_signup_max_per_hour = 2
    app.config.gateway_signup_max_per_hour_per_address = 5
    assert (await _signup_from(app, "203.0.113.1", "a@example.com")).status_code == 201
    assert (await _signup_from(app, "203.0.113.2", "b@example.com")).status_code == 201
    refused = await _signup_from(app, "203.0.113.3", "c@example.com")
    assert refused.status_code == 429
    assert refused.json()["detail"] == (
        "Too many sign-ups in the last hour. Try again later."
    )


async def test_an_address_signs_up_again_once_its_hour_is_over(signup_app):
    app = signup_app
    app.config.gateway_signup_max_per_hour_per_address = 1
    assert (await _signup_from(app, "203.0.113.7", "a@example.com")).status_code == 201
    assert (await _signup_from(app, "203.0.113.7", "b@example.com")).status_code == 429

    async with app.factory() as session:
        await session.execute(
            text(
                "UPDATE auth_attempts SET"
                " window_started_at = window_started_at - interval '61 minutes',"
                " locked_until = locked_until - interval '61 minutes',"
                " expires_at = expires_at - interval '61 minutes'"
            )
        )
        await session.commit()

    response = await _signup_from(app, "203.0.113.7", "b@example.com")
    assert response.status_code == 201, response.text


async def test_sign_ups_through_a_proxy_are_left_to_the_deployment_wide_cap(
    signup_app,
):
    """From a private address, every client behind the proxy shares it."""
    app = signup_app
    app.config.gateway_signup_max_per_hour_per_address = 1
    assert (await _signup_from(app, "10.0.0.7", "a@example.com")).status_code == 201
    assert (await _signup_from(app, "10.0.0.7", "b@example.com")).status_code == 201


@pytest.fixture
def reported(monkeypatch):
    """What sign-up and the cloud machine routes report."""
    service, sink = recording_telemetry()
    monkeypatch.setattr(auth_routes, "current_telemetry", lambda: service)
    monkeypatch.setattr(hosted_machines, "current_telemetry", lambda: service)
    monkeypatch.setattr(gw_deps, "current_telemetry", lambda: service)
    return sink


async def test_a_sign_up_reports_the_account_and_the_new_machine(signup_app, reported):
    assert (await _signup(signup_app)).status_code == 201

    assert reported.events("account_created") == [
        {
            "method": "signup",
            "email_kind": "work",
            "with_invitation": False,
            "referral": "none",
        }
    ]
    assert reported.events("cloud_machine_requested") == [{"change": "new"}]


async def test_signing_up_and_in_are_reported_as_the_person(signup_app, reported):
    """Under one pseudonym, and never the account id itself."""
    assert (await _signup(signup_app)).status_code == 201
    login = await signup_app.client.post(
        "/auth/login", json={"email": "new.person@example.com", "password": PASSWORD}
    )
    assert login.status_code == 200, login.text
    user = await _user(signup_app, "new.person@example.com")

    assert reported.events("signed_in") == [{"method": "password"}]
    assert reported.events("workspace_member_joined") == [
        {"via": "default_workspace", "role": "member"}
    ]
    people = {
        record.identity["user_id"]
        for record in reported.sent
        if record.name in ("switch_core.account_created", "switch_core.signed_in")
    }
    assert len(people) == 1
    assert user.id not in people


async def test_a_sign_up_says_where_its_link_came_from(signup_app, reported):
    """A closed category the dashboard read from the link, never the link: a
    value that is not one is `other`, and never refuses the sign-up."""
    for email, referral in (
        ("linked@example.com", "github"),
        ("odd@example.com", "a-blog.example"),
    ):
        response = await signup_app.client.post(
            "/auth/signup",
            json={"email": email, "password": PASSWORD},
            headers={"X-Switch-Referral": referral},
        )
        assert response.status_code == 201, response.text

    assert [event["referral"] for event in reported.events("account_created")] == [
        "github",
        "other",
    ]


async def test_a_claim_that_changes_nothing_is_not_reported(signup_app, reported):
    await _signup(signup_app)
    assert (await _ensure(signup_app, "new.person@example.com")).status_code == 200

    assert reported.events("cloud_machine_requested") == [{"change": "new"}]


async def test_a_claim_that_starts_a_sleeping_machine_says_so(signup_app, reported):
    app = signup_app
    await _signup(app)
    (machine,) = await _machines(app)
    with tenant_scope(TENANT_ZERO_ID):
        async with app.factory() as session:
            row = await session.get(CloudMachine, machine.id)
            assert row is not None
            row.desired_state = "stopped"
            row.stop_reason = "idle"
            await session.commit()

    assert (await _ensure(app, "new.person@example.com")).status_code == 200

    assert reported.events("cloud_machine_requested") == [
        {"change": "new"},
        {"change": "restarted"},
    ]


async def test_refused_sign_ups_say_why(signup_app, reported):
    app = signup_app
    assert (await _signup(app)).status_code == 201
    assert (await _signup(app)).status_code == 409
    app.config.gateway_signup_open = False
    assert (await _signup(app, email="later@example.com")).status_code == 403

    assert reported.events("signup_refused") == [
        {"reason": "email_taken"},
        {"reason": "disabled"},
    ]
    assert reported.events("account_created") == [
        {
            "method": "signup",
            "email_kind": "work",
            "with_invitation": False,
            "referral": "none",
        }
    ]


async def test_a_sign_up_over_the_hourly_cap_is_reported_as_rate_limited(
    signup_app, reported
):
    signup_app.config.gateway_signup_max_per_hour = 1
    assert (await _signup(signup_app, email="first@example.com")).status_code == 201
    assert (await _signup(signup_app, email="second@example.com")).status_code == 429

    assert reported.events("signup_refused") == [{"reason": "rate_limited"}]


REFUSED_HEADER = "x-amzn-waf-signup-refused"


async def test_a_sign_up_the_edge_marks_as_refused_creates_no_account(
    signup_app, reported
):
    app = signup_app
    app.config.gateway_signup_refused_header = REFUSED_HEADER
    refused = await app.client.post(
        "/auth/signup",
        json={"email": "far.away@example.com", "password": PASSWORD},
        headers={REFUSED_HEADER: "country"},
    )
    assert refused.status_code == 403
    assert refused.json()["detail"] == (
        "New Switch accounts are not available in your country."
    )
    async with app.factory() as session:
        assert await session.scalar(select(func.count()).select_from(User)) == 0
    assert reported.events("signup_refused") == [{"reason": "country"}]

    assert (await _signup(app, email="nearby@example.com")).status_code == 201


async def test_the_refused_header_is_ignored_while_no_header_is_configured(
    signup_app,
):
    response = await signup_app.client.post(
        "/auth/signup",
        json={"email": "far.away@example.com", "password": PASSWORD},
        headers={REFUSED_HEADER: "country"},
    )
    assert response.status_code == 201


async def test_the_owner_stopping_and_starting_their_machine_is_reported(
    signup_app, reported
):
    app = signup_app
    await _signup(app)
    app.identity["user"] = await _user(app, "new.person@example.com")
    (machine,) = await _machines(app)

    with tenant_scope(TENANT_ZERO_ID):
        stopped = await app.client.post(
            f"/hosted-machines/{machine.id}/lifecycle",
            json={"action": "stop", "revision": machine.revision},
        )
        assert stopped.status_code == 200, stopped.text
        started = await app.client.post(
            f"/hosted-machines/{machine.id}/lifecycle",
            json={"action": "start", "revision": stopped.json()["machine"]["revision"]},
        )
        assert started.status_code == 200, started.text

    assert reported.events("cloud_machine_stopped") == [{}]
    assert reported.events("cloud_machine_started") == [{"stopped_by": "owner"}]
    assert reported.events("cloud_machine_woken") == []


async def _plain_user(app, email: str) -> User:
    with tenant_scope(TENANT_ZERO_ID):
        async with app.factory() as session:
            user = User(name=email.split("@")[0], email=email, role="user")
            await UserStore().create(session, user)
            await session.commit()
            return user


async def test_a_sign_in_warms_the_machine_where_getting_started_on_the_web_is_on(
    signup_app,
):
    app = signup_app
    user = await _plain_user(app, "sso@example.com")
    settings = app.app.state.hosted_controller_settings

    app.config.hosted_agents_enabled = False
    await hosted_machines.warm_after_sign_in(
        app.factory, user.id, TENANT_ZERO_ID, app.config, settings
    )
    assert await _machines(app) == []

    app.config.hosted_agents_enabled = True
    await hosted_machines.warm_after_sign_in(
        app.factory, user.id, None, app.config, settings
    )
    assert await _machines(app) == []

    await hosted_machines.warm_after_sign_in(
        app.factory, user.id, TENANT_ZERO_ID, app.config, settings
    )
    (machine,) = await _machines(app)
    assert (machine.owner_id, machine.desired_state) == (user.id, "running")


async def test_with_a_warm_pool_a_sign_in_takes_no_box(signup_app) -> None:
    """With a box cluster and a warm pool, a sign-in starts nothing, as a
    sign-up doesn't: pool boxes go to people when they first start."""
    app = signup_app
    app.config.hosted_box_provisioning = True
    app.config.hosted_pool_size = 1
    user = await _plain_user(app, "pool@example.com")
    await hosted_machines.warm_after_sign_in(
        app.factory,
        user.id,
        TENANT_ZERO_ID,
        app.config,
        app.app.state.hosted_controller_settings,
    )
    assert await _machines(app) == []


async def test_a_sign_in_that_cannot_have_a_machine_still_signs_in(signup_app):
    app = signup_app
    app.config.hosted_launch_capacity = 0
    user = await _plain_user(app, "sso@example.com")
    await hosted_machines.warm_after_sign_in(
        app.factory,
        user.id,
        TENANT_ZERO_ID,
        app.config,
        app.app.state.hosted_controller_settings,
    )
    assert await _machines(app) == []
