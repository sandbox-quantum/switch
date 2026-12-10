"""A confirmed address (`users.email_verified_at`) as a property of the
account: what sets it, what clears it, the routes that need it, and the link
that confirms it (`gateway/email_verification.py`)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import AuthAttempt, Invitation, TenantMember, User
from switch_core.db.session_scope import tenant_session
from switch_core.db.stores.invitation_store import InvitationStore
from switch_core.db.stores.join_domain_store import JoinDomainStore
from switch_core.db.stores.user_store import UnconfirmedAccountLinkError, UserStore
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.email_verification import (
    EMAIL_UNVERIFIED,
    LINKS_PER_DAY,
    MOST_UNANSWERED,
    Confirmation,
    seal_confirmation,
)
from switch_core.gateway.email_verification import router as email_router
from switch_core.gateway.invite_mail import EmailConfirmationEmail, InviteEmailFailed
from switch_core.gateway.tenants import UNCONFIRMED_DOMAIN_REFUSAL
from switch_core.keys import Purpose
from tests.switch_core.gateway.test_tenant_api_routes import (
    _KEYRING,
    TENANT_A,
    TENANT_B,
    _client,
    _make_member,
    _make_tenant,
    _token,
)
from tests.switch_core.gateway.test_tenant_api_routes import _app as _tenant_app

ISSUER = "https://idp.example"


class _Mailer:
    def __init__(self, *, fail: bool = False) -> None:
        self.sent: list[EmailConfirmationEmail] = []
        self.fail = fail

    async def send_email_confirmation(self, email: EmailConfirmationEmail) -> None:
        if self.fail:
            raise InviteEmailFailed("the relay said no")
        self.sent.append(email)


def _with_confirmation(
    session_factory: async_sessionmaker[AsyncSession],
    mailer: _Mailer | None,
    *,
    email_confirmations_per_day: int = 500,
) -> FastAPI:
    app = _app(session_factory, email_confirmations_per_day=email_confirmations_per_day)
    app.include_router(email_router)
    app.dependency_overrides[gw_deps.get_email_confirmation_mailer] = lambda: mailer
    return app


async def _unconfirmed(
    session_factory: async_sessionmaker[AsyncSession],
    name: str,
    *,
    tenant_id: str | None = None,
    password_hash: str | None = None,
) -> tuple[str, str]:
    """An account whose address is not confirmed, and its cookie."""
    email = f"{name}@example.invalid"
    async with session_factory() as session:
        user = User(name=name, email=email, role="user", password_hash=password_hash)
        session.add(user)
        await session.flush()
        if tenant_id is not None:
            session.add(
                TenantMember(tenant_id=tenant_id, user_id=user.id, role="member")
            )
        await session.commit()
        return user.id, _token(user.id, email, tenant_id)


async def _user(
    session_factory: async_sessionmaker[AsyncSession], user_id: str
) -> User:
    async with session_factory() as session:
        user = await session.get(User, user_id)
        assert user is not None
        return user


async def _mint(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: str,
    admin_id: str,
    email: str | None,
) -> tuple[str, str]:
    async with tenant_session(session_factory, tenant_id) as session:
        invitation, token = await InvitationStore().create(
            session,
            role="member",
            email=email,
            expires_at=datetime.now(UTC) + timedelta(days=7),
            uses_remaining=1,
            created_by=admin_id,
        )
        await session.commit()
        return invitation.id, token


def _app(session_factory: async_sessionmaker[AsyncSession], **options: int) -> FastAPI:
    """The tenant routes on Switch Cloud, the one kind of server that asks
    for a confirmed address."""
    return _tenant_app(session_factory, deployment_kind="switch_cloud", **options)


def _refused_as_unconfirmed(response: httpx.Response) -> None:
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["error"] == EMAIL_UNVERIFIED


def _token_of(email: EmailConfirmationEmail) -> str:
    return email.link.split("#token=", 1)[1]


# ── What sets it ─────────────────────────────────────────────────────────────


class TestSigningIn:
    async def _sign_in(
        self,
        session: AsyncSession,
        *,
        email: str,
        sub: str,
        verified: bool,
    ) -> User:
        user, _ = await UserStore().get_or_create_oidc_user(
            session,
            iss=ISSUER,
            email=email,
            name="Someone",
            sub=sub,
            email_verified=verified,
            join_tenant=False,
            link_by_email=True,
            create_allowed=True,
            match_legacy=False,
        )
        await session.commit()
        return user

    async def test_a_first_sign_in_with_a_verified_address_confirms_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            user = await self._sign_in(
                session, email="ada@example.invalid", sub="ada", verified=True
            )
        assert (await _user(session_factory, user.id)).email_verified_at is not None

    async def test_an_unverified_sign_in_leaves_it_unconfirmed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        # GATEWAY_OIDC_REQUIRE_EMAIL_VERIFIED=false lets such a sign-in in;
        # it proves nothing about the address.
        async with session_factory() as session:
            user = await self._sign_in(
                session, email="bo@example.invalid", sub="bo", verified=False
            )
            again = await self._sign_in(
                session, email="bo@example.invalid", sub="bo", verified=False
            )
        assert again.id == user.id
        assert (await _user(session_factory, user.id)).email_verified_at is None

    async def test_a_returning_verified_sign_in_confirms_the_address(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            user = await self._sign_in(
                session, email="cy@example.invalid", sub="cy", verified=False
            )
            await self._sign_in(
                session, email="CY@example.invalid", sub="cy", verified=True
            )
        assert (await _user(session_factory, user.id)).email_verified_at is not None

    async def test_a_verified_address_that_is_not_the_accounts_confirms_nothing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        # The identity provider's address changed since the account was made;
        # it vouches for that one, not the account's.
        async with session_factory() as session:
            user = await self._sign_in(
                session, email="dee@example.invalid", sub="dee", verified=False
            )
            await self._sign_in(
                session, email="dee@elsewhere.invalid", sub="dee", verified=True
            )
        assert (await _user(session_factory, user.id)).email_verified_at is None

    async def test_an_unconfirmed_password_account_is_not_linked(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        squatter, _ = await _unconfirmed(
            session_factory, "eve", password_hash="not-a-real-hash"
        )
        async with session_factory() as session:
            with pytest.raises(UnconfirmedAccountLinkError, match="never confirmed"):
                await self._sign_in(
                    session, email="eve@example.invalid", sub="real-eve", verified=True
                )
        async with session_factory() as session:
            assert (
                await UserStore().get_by_oidc_identity(
                    session, iss=ISSUER, sub="real-eve", match_legacy=False
                )
                is None
            )
        assert (await _user(session_factory, squatter)).email_verified_at is None

    async def test_an_unconfirmed_oidc_account_is_not_linked_to_a_different_identity(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            squatter = await self._sign_in(
                session,
                email="eve2@example.invalid",
                sub="squatter-eve2",
                verified=False,
            )
        async with session_factory() as session:
            with pytest.raises(UnconfirmedAccountLinkError, match="never confirmed"):
                await self._sign_in(
                    session,
                    email="eve2@example.invalid",
                    sub="real-eve2",
                    verified=True,
                )
        async with session_factory() as session:
            assert (
                await UserStore().get_by_oidc_identity(
                    session, iss=ISSUER, sub="real-eve2", match_legacy=False
                )
                is None
            )
        assert (await _user(session_factory, squatter.id)).email_verified_at is None

    async def test_a_confirmed_password_account_is_linked(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            owner = User(
                name="fay",
                email="fay@example.invalid",
                role="user",
                password_hash="not-a-real-hash",
                email_verified_at=datetime.now(UTC),
            )
            session.add(owner)
            await session.commit()
            owner_id = owner.id
        async with session_factory() as session:
            linked = await self._sign_in(
                session, email="fay@example.invalid", sub="fay", verified=True
            )
        assert linked.id == owner_id

    async def test_an_account_without_a_password_is_linked_and_confirmed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        # Nobody holds a credential to it that the address's owner lacks.
        account, _ = await _unconfirmed(session_factory, "gus")
        async with session_factory() as session:
            linked = await self._sign_in(
                session, email="gus@example.invalid", sub="gus", verified=True
            )
        assert linked.id == account
        assert (await _user(session_factory, account)).email_verified_at is not None

    async def test_an_unconfirmed_oidc_account_is_not_linked_to_another_identity(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        async with session_factory() as session:
            squatter = await self._sign_in(
                session,
                email="ida@example.invalid",
                sub="squatter-ida",
                verified=False,
            )
        async with session_factory() as session:
            with pytest.raises(UnconfirmedAccountLinkError, match="never confirmed"):
                await self._sign_in(
                    session, email="ida@example.invalid", sub="real-ida", verified=True
                )
        async with session_factory() as session:
            assert (
                await UserStore().get_by_oidc_identity(
                    session, iss=ISSUER, sub="real-ida", match_legacy=False
                )
                is None
            )
        assert (await _user(session_factory, squatter.id)).email_verified_at is None


# ── What clears it ───────────────────────────────────────────────────────────


class TestChangingTheAddress:
    async def _confirmed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> str:
        now = datetime.now(UTC)
        async with session_factory() as session:
            user = User(
                name="hal",
                email="hal@example.invalid",
                role="user",
                email_verified_at=now,
                email_confirmation_sent_at=now,
            )
            session.add(user)
            await session.commit()
            return user.id

    async def _set(
        self, session_factory: async_sessionmaker[AsyncSession], user_id: str, **values
    ) -> None:
        async with session_factory() as session:
            await session.execute(
                update(User).where(User.id == user_id).values(**values)
            )
            await session.commit()

    async def test_another_address_forgets_it_was_confirmed(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await self._confirmed(session_factory)
        await self._set(session_factory, user_id, email="hal@elsewhere.invalid")
        user = await _user(session_factory, user_id)
        assert (user.email_verified_at, user.email_confirmation_sent_at) == (None, None)

    async def test_a_change_of_case_alone_keeps_it(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await self._confirmed(session_factory)
        await self._set(session_factory, user_id, email="Hal@Example.invalid")
        assert (await _user(session_factory, user_id)).email_verified_at is not None

    async def test_a_change_that_confirms_the_new_address_keeps_that(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id = await self._confirmed(session_factory)
        proven = datetime.now(UTC) + timedelta(seconds=5)
        await self._set(
            session_factory,
            user_id,
            email="hal@elsewhere.invalid",
            email_verified_at=proven,
        )
        assert (await _user(session_factory, user_id)).email_verified_at == proven


# ── The routes that need it ──────────────────────────────────────────────────


class TestInvitations:
    async def test_an_addressed_invitation_waits_for_a_confirmed_address(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await _make_tenant(session_factory, TENANT_A)
        admin = await _make_member(
            session_factory, name="inviter", tenant_id=TENANT_A, role="admin"
        )
        invitee, cookie = await _unconfirmed(session_factory, "ivy")
        invitation_id, token = await _mint(
            session_factory,
            tenant_id=TENANT_A,
            admin_id=admin,
            email="ivy@example.invalid",
        )
        app = _app(session_factory)

        async with _client(app, cookie) as client:
            _refused_as_unconfirmed(
                await client.post("/invitations/preview", json={"token": token})
            )
            _refused_as_unconfirmed(
                await client.post("/invitations/accept", json={"token": token})
            )
            _refused_as_unconfirmed(await client.get("/invitations/mine"))
            _refused_as_unconfirmed(
                await client.post(
                    "/invitations/mine/accept",
                    json={"tenant_id": TENANT_A, "invitation_id": invitation_id},
                )
            )

        async with tenant_session(session_factory, TENANT_A) as session:
            assert await UserStore().tenant_role(session, TENANT_A, invitee) is None
            invitation = await session.scalar(
                select(Invitation).where(Invitation.id == invitation_id)
            )
            assert invitation is not None and invitation.uses_remaining == 1

        async with session_factory() as session:
            await session.execute(
                update(User)
                .where(User.id == invitee)
                .values(email_verified_at=datetime.now(UTC))
            )
            await session.commit()
        async with _client(app, cookie) as client:
            listed = await client.get("/invitations/mine")
            accepted = await client.post("/invitations/accept", json={"token": token})
        assert [row["id"] for row in listed.json()] == [invitation_id]
        assert accepted.status_code == 200, accepted.text

    @pytest.mark.parametrize("kind", ["self_hosted", "managed_by_console"])
    async def test_off_switch_cloud_an_unconfirmed_address_is_taken_as_given(
        self, session_factory: async_sessionmaker[AsyncSession], kind: str
    ) -> None:
        await _make_tenant(session_factory, TENANT_A)
        admin = await _make_member(
            session_factory, name="inviter", tenant_id=TENANT_A, role="admin"
        )
        _invitee, cookie = await _unconfirmed(session_factory, "ivy")
        invitation_id, token = await _mint(
            session_factory,
            tenant_id=TENANT_A,
            admin_id=admin,
            email="ivy@example.invalid",
        )
        app = _tenant_app(session_factory, deployment_kind=kind)

        async with _client(app, cookie) as client:
            listed = await client.get("/invitations/mine")
            accepted = await client.post("/invitations/accept", json={"token": token})
        assert [row["id"] for row in listed.json()] == [invitation_id]
        assert accepted.status_code == 200, accepted.text

    async def test_a_shareable_link_names_no_address_to_confirm(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await _make_tenant(session_factory, TENANT_A)
        admin = await _make_member(
            session_factory, name="linker", tenant_id=TENANT_A, role="admin"
        )
        _invitee, cookie = await _unconfirmed(session_factory, "jo")
        _id, token = await _mint(
            session_factory, tenant_id=TENANT_A, admin_id=admin, email=None
        )

        async with _client(_app(session_factory), cookie) as client:
            accepted = await client.post("/invitations/accept", json={"token": token})

        assert accepted.status_code == 200, accepted.text


class TestJoiningByDomain:
    async def _open_workspace(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await _make_tenant(session_factory, TENANT_A)
        admin = await _make_member(
            session_factory, name="opener", tenant_id=TENANT_A, role="admin"
        )
        async with tenant_session(session_factory, TENANT_A) as session:
            await JoinDomainStore().add(
                session, domain="example.invalid", created_by=admin
            )
            await session.commit()

    async def test_an_unconfirmed_address_neither_sees_nor_joins(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await self._open_workspace(session_factory)
        joiner, cookie = await _unconfirmed(session_factory, "kit")

        async with _client(_app(session_factory), cookie) as client:
            _refused_as_unconfirmed(await client.get("/joinable-tenants"))
            _refused_as_unconfirmed(
                await client.post(f"/joinable-tenants/{TENANT_A}/join")
            )

        async with tenant_session(session_factory, TENANT_A) as session:
            assert await UserStore().tenant_role(session, TENANT_A, joiner) is None

    async def test_a_confirmed_address_sees_and_joins(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await self._open_workspace(session_factory)
        await _make_tenant(session_factory, TENANT_B)
        joiner = await _make_member(
            session_factory, name="lee", tenant_id=TENANT_B, role="member"
        )
        cookie = _token(joiner, "lee@example.invalid", TENANT_B)

        async with _client(_app(session_factory), cookie) as client:
            listed = await client.get("/joinable-tenants")
            joined = await client.post(f"/joinable-tenants/{TENANT_A}/join")

        assert [row["tenant_id"] for row in listed.json()] == [TENANT_A]
        assert joined.status_code == 200, joined.text

    async def test_an_unconfirmed_admin_cannot_open_a_workspace_to_their_domain(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        await _make_tenant(session_factory, TENANT_A)
        admin, _ = await _unconfirmed(session_factory, "max")
        async with session_factory() as session:
            session.add(TenantMember(tenant_id=TENANT_A, user_id=admin, role="admin"))
            await session.commit()
        cookie = _token(admin, "max@example.invalid", TENANT_A)

        async with _client(_app(session_factory), cookie) as client:
            listed = await client.get(f"/tenants/{TENANT_A}/join-domains")
            added = await client.post(
                f"/tenants/{TENANT_A}/join-domains", json={"domain": "example.invalid"}
            )

        assert listed.json()["own_domain_refusal"] == UNCONFIRMED_DOMAIN_REFUSAL
        _refused_as_unconfirmed(added)


# ── The link that confirms it ────────────────────────────────────────────────


class TestTheConfirmationLink:
    async def test_the_mailed_link_confirms_the_address_once(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id, cookie = await _unconfirmed(session_factory, "ned")
        mailer = _Mailer()
        app = _with_confirmation(session_factory, mailer)

        async with _client(app, cookie) as client:
            sent = await client.post("/auth/email/confirmation")
            assert sent.status_code == 200, sent.text
            assert sent.json() == {
                "status": "sent",
                "email": "ned@example.invalid",
                "retry_after_seconds": 300,
            }
            (email,) = mailer.sent
            assert email.to == "ned@example.invalid"
            assert email.link.startswith(
                "https://switch.example.com/confirm-email#token="
            )
            token = _token_of(email)

            first = await client.post("/auth/email/confirm", json={"token": token})
            assert first.status_code == 200, first.text
            assert first.json() == {
                "email": "ned@example.invalid",
                "already_confirmed": False,
            }
            again = await client.post("/auth/email/confirm", json={"token": token})
            assert again.json()["already_confirmed"] is True

            refused = await client.post("/auth/email/confirmation")
            assert refused.status_code == 409, refused.text

        user = await _user(session_factory, user_id)
        assert user.email_verified_at is not None
        assert user.email_confirmation_sent_at is None

    async def test_a_used_link_does_not_confirm_the_address_again(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        # Confirmed, then forgotten (the address changed and changed back):
        # the old link is spent, so the address needs proving again.
        user_id, cookie = await _unconfirmed(session_factory, "oz")
        mailer = _Mailer()
        app = _with_confirmation(session_factory, mailer)
        async with _client(app, cookie) as client:
            await client.post("/auth/email/confirmation")
            token = _token_of(mailer.sent[0])
            assert (
                await client.post("/auth/email/confirm", json={"token": token})
            ).status_code == 200
        async with session_factory() as session:
            for address in ("oz@elsewhere.invalid", "oz@example.invalid"):
                await session.execute(
                    update(User).where(User.id == user_id).values(email=address)
                )
            await session.commit()

        async with _client(app, cookie) as client:
            reused = await client.post("/auth/email/confirm", json={"token": token})

        assert reused.status_code == 400, reused.text
        assert (await _user(session_factory, user_id)).email_verified_at is None

    async def test_an_expired_link_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id, cookie = await _unconfirmed(session_factory, "pam")
        sent_at = datetime.now(UTC) - timedelta(hours=25)
        async with session_factory() as session:
            await session.execute(
                update(User)
                .where(User.id == user_id)
                .values(email_confirmation_sent_at=sent_at)
            )
            await session.commit()
        payload = json.dumps(
            {
                "uid": user_id,
                "email": "pam@example.invalid",
                "sent": sent_at.isoformat(),
            }
        ).encode()
        fernet = Fernet(
            base64.urlsafe_b64encode(_KEYRING.derive(Purpose.EMAIL_CONFIRMATION))
        )
        token = fernet.encrypt_at_time(payload, int(sent_at.timestamp())).decode()

        async with _client(
            _with_confirmation(session_factory, _Mailer()), cookie
        ) as client:
            response = await client.post("/auth/email/confirm", json={"token": token})

        assert response.status_code == 400, response.text
        assert "expired" in response.json()["detail"]
        assert (await _user(session_factory, user_id)).email_verified_at is None

    async def test_a_newer_link_ends_the_one_before(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id, cookie = await _unconfirmed(session_factory, "quin")
        mailer = _Mailer()
        app = _with_confirmation(session_factory, mailer)
        async with _client(app, cookie) as client:
            await client.post("/auth/email/confirmation")
            async with session_factory() as session:
                await session.execute(
                    update(User)
                    .where(User.id == user_id)
                    .values(
                        email_confirmation_sent_at=datetime.now(UTC)
                        - timedelta(minutes=10)
                    )
                )
                await session.commit()
            await client.post("/auth/email/confirmation")
            older, newer = (_token_of(email) for email in mailer.sent)

            stale = await client.post("/auth/email/confirm", json={"token": older})
            fresh = await client.post("/auth/email/confirm", json={"token": newer})

        assert stale.status_code == 400, stale.text
        assert fresh.status_code == 200, fresh.text

    async def test_a_link_for_another_account_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        # Someone who signed up with another person's address can't have that
        # person confirm it by opening the link signed in as themselves.
        squatter, _ = await _unconfirmed(session_factory, "rex")
        sent_at = datetime.now(UTC)
        async with session_factory() as session:
            await session.execute(
                update(User)
                .where(User.id == squatter)
                .values(email_confirmation_sent_at=sent_at)
            )
            await session.commit()
        token = seal_confirmation(
            Confirmation(
                user_id=squatter, email="rex@example.invalid", sent_at=sent_at
            ),
            keyring=_KEYRING,
        )
        _owner, cookie = await _unconfirmed(session_factory, "sue")

        async with _client(
            _with_confirmation(session_factory, _Mailer()), cookie
        ) as client:
            response = await client.post("/auth/email/confirm", json={"token": token})

        assert response.status_code == 403, response.text
        assert (await _user(session_factory, squatter)).email_verified_at is None

    async def test_asking_again_within_minutes_says_the_link_already_went_out(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        _user_id, cookie = await _unconfirmed(session_factory, "tam")
        mailer = _Mailer()
        async with _client(
            _with_confirmation(session_factory, mailer), cookie
        ) as client:
            assert (await client.post("/auth/email/confirmation")).status_code == 200
            again = await client.post("/auth/email/confirmation")

        assert again.status_code == 200, again.text
        body = again.json()
        assert body["status"] == "already_sent"
        assert body["email"] == "tam@example.invalid"
        assert 0 < body["retry_after_seconds"] <= 300
        assert len(mailer.sent) == 1

    async def test_a_link_the_relay_refused_does_not_count(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id, cookie = await _unconfirmed(session_factory, "uma")
        failing = _Mailer(fail=True)
        app = _with_confirmation(session_factory, failing)
        async with _client(app, cookie) as client:
            response = await client.post("/auth/email/confirmation")
        assert response.status_code == 502, response.text
        # Retrying may never help (a relay refusing the address), so it says
        # where to turn: on Switch Cloud, the one server that asks for a
        # confirmed address, its support address.
        support = app.dependency_overrides[gw_deps.get_config]().gateway_support_email
        assert response.json()["detail"] == (
            f"We couldn't send the email. Try again later, or contact {support} "
            "if it keeps happening."
        )
        user = await _user(session_factory, user_id)
        assert user.email_confirmation_sent_at is None
        assert user.email_confirmations_sent == []
        async with session_factory() as session:
            server_count = await session.scalar(
                select(AuthAttempt.attempts).where(
                    AuthAttempt.kind == "email_confirmation_server"
                )
            )
        assert server_count == 0

        working = _Mailer()
        async with _client(
            _with_confirmation(session_factory, working), cookie
        ) as client:
            assert (await client.post("/auth/email/confirmation")).status_code == 200
        assert len(working.sent) == 1

    async def test_a_server_without_a_relay_says_so(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        _user_id, cookie = await _unconfirmed(session_factory, "vic")
        async with _client(_with_confirmation(session_factory, None), cookie) as client:
            response = await client.post("/auth/email/confirmation")
        assert response.status_code == 503, response.text
        assert "can't send e-mail" in response.json()["detail"]

    async def test_a_token_this_server_did_not_seal_is_refused(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        _user_id, cookie = await _unconfirmed(session_factory, "wes")
        async with _client(
            _with_confirmation(session_factory, _Mailer()), cookie
        ) as client:
            response = await client.post(
                "/auth/email/confirm", json={"token": "not-a-token"}
            )
        assert response.status_code == 400, response.text


# ── How many links may be sent ───────────────────────────────────────────────


async def _sent_before(
    session_factory: async_sessionmaker[AsyncSession],
    user_id: str,
    times: list[datetime],
) -> None:
    """Record links as mailed to the account at `times`, the last one its
    newest."""
    async with session_factory() as session:
        await session.execute(
            update(User)
            .where(User.id == user_id)
            .values(
                email_confirmations_sent=times, email_confirmation_sent_at=times[-1]
            )
        )
        await session.commit()


def _hours_ago(*hours: float) -> list[datetime]:
    now = datetime.now(UTC)
    return [now - timedelta(hours=h) for h in hours]


class TestLimitsOnSendingLinks:
    async def test_an_account_gets_a_few_links_a_day(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id, cookie = await _unconfirmed(session_factory, "abe")
        await _sent_before(
            session_factory, user_id, _hours_ago(*range(LINKS_PER_DAY, 0, -1))
        )
        mailer = _Mailer()
        async with _client(
            _with_confirmation(session_factory, mailer), cookie
        ) as client:
            refused = await client.post("/auth/email/confirmation")

        assert refused.status_code == 429, refused.text
        assert refused.json()["detail"]["error"] == "daily_limit"
        assert "abe@example.invalid" in refused.json()["detail"]["message"]
        # The oldest of the five, five hours ago, leaves the day in nineteen.
        retry_after = int(refused.headers["Retry-After"])
        assert 18 * 3600 < retry_after <= 19 * 3600
        assert mailer.sent == []

    async def test_links_older_than_a_day_leave_the_daily_count(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id, cookie = await _unconfirmed(session_factory, "bea")
        await _sent_before(
            session_factory,
            user_id,
            _hours_ago(30, 29, 28, 27, *range(LINKS_PER_DAY - 1, 0, -1)),
        )
        mailer = _Mailer()
        async with _client(
            _with_confirmation(session_factory, mailer), cookie
        ) as client:
            sent = await client.post("/auth/email/confirmation")

        assert sent.status_code == 200, sent.text
        assert sent.json()["status"] == "sent"
        assert len(mailer.sent) == 1
        user = await _user(session_factory, user_id)
        assert len(user.email_confirmations_sent) == 4 + LINKS_PER_DAY

    async def test_too_many_unanswered_links_stop_until_an_operator_confirms(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id, cookie = await _unconfirmed(session_factory, "cy")
        await _sent_before(
            session_factory,
            user_id,
            _hours_ago(*(24 * day for day in range(MOST_UNANSWERED, 0, -1))),
        )
        mailer = _Mailer()
        async with _client(
            _with_confirmation(session_factory, mailer), cookie
        ) as client:
            refused = await client.post("/auth/email/confirmation")

        assert refused.status_code == 429, refused.text
        assert refused.json()["detail"]["error"] == "too_many_unanswered"
        assert "administrator" in refused.json()["detail"]["message"]
        assert "Retry-After" not in refused.headers
        assert mailer.sent == []

    async def test_confirming_the_address_forgets_the_links_sent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        # However it is confirmed: here as an operator would, by setting it.
        user_id, _cookie = await _unconfirmed(session_factory, "dot")
        await _sent_before(session_factory, user_id, _hours_ago(3, 2, 1))
        async with session_factory() as session:
            await session.execute(
                update(User)
                .where(User.id == user_id)
                .values(email_verified_at=datetime.now(UTC))
            )
            await session.commit()

        user = await _user(session_factory, user_id)
        assert user.email_confirmations_sent == []
        assert user.email_confirmation_sent_at is None

    async def test_a_new_address_starts_with_no_links_sent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id, _cookie = await _unconfirmed(session_factory, "eve")
        await _sent_before(
            session_factory,
            user_id,
            _hours_ago(*(24 * day for day in range(MOST_UNANSWERED, 0, -1))),
        )
        async with session_factory() as session:
            await session.execute(
                update(User)
                .where(User.id == user_id)
                .values(email="eve@elsewhere.invalid")
            )
            await session.commit()

        user = await _user(session_factory, user_id)
        assert user.email_confirmations_sent == []
        assert user.email_confirmation_sent_at is None

    async def test_a_change_of_case_keeps_the_links_sent(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        user_id, _cookie = await _unconfirmed(session_factory, "fay")
        await _sent_before(session_factory, user_id, _hours_ago(2, 1))
        async with session_factory() as session:
            await session.execute(
                update(User)
                .where(User.id == user_id)
                .values(email="Fay@example.invalid")
            )
            await session.commit()

        assert (
            len((await _user(session_factory, user_id)).email_confirmations_sent) == 2
        )

    async def test_the_server_sends_so_many_links_a_day(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        _first, first_cookie = await _unconfirmed(session_factory, "gus")
        _second, second_cookie = await _unconfirmed(session_factory, "hal")
        mailer = _Mailer()
        app = _with_confirmation(session_factory, mailer, email_confirmations_per_day=1)
        async with _client(app, first_cookie) as client:
            sent = await client.post("/auth/email/confirmation")
        async with _client(app, second_cookie) as client:
            refused = await client.post("/auth/email/confirmation")

        assert sent.status_code == 200, sent.text
        assert refused.status_code == 429, refused.text
        assert refused.json()["detail"]["error"] == "server_limit"
        assert 0 < int(refused.headers["Retry-After"]) <= 24 * 3600
        assert len(mailer.sent) == 1
        # Refused, it was not counted against the account.
        assert (await _user(session_factory, _second)).email_confirmations_sent == []

    async def test_the_servers_count_starts_again_after_a_day(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        _user_id, cookie = await _unconfirmed(session_factory, "ian")
        day_ago = datetime.now(UTC) - timedelta(hours=25)
        async with session_factory() as session:
            session.add(
                AuthAttempt(
                    kind="email_confirmation_server",
                    key="server",
                    attempts=1,
                    window_started_at=day_ago,
                    locked_until=None,
                    expires_at=day_ago + timedelta(days=1),
                )
            )
            await session.commit()
        mailer = _Mailer()
        app = _with_confirmation(session_factory, mailer, email_confirmations_per_day=1)
        async with _client(app, cookie) as client:
            sent = await client.post("/auth/email/confirmation")

        assert sent.status_code == 200, sent.text
        assert len(mailer.sent) == 1


def test_a_failed_send_names_switch_clouds_support_address_and_no_one_elses() -> None:
    from types import SimpleNamespace

    from switch_core.gateway.email_verification import _not_sent_message

    cloud = SimpleNamespace(
        deployment_kind="switch_cloud", gateway_support_email="help@example.com"
    )
    self_hosted = SimpleNamespace(
        deployment_kind="self_hosted", gateway_support_email="help@example.com"
    )
    assert _not_sent_message(cloud) == (  # type: ignore[arg-type]
        "We couldn't send the email. Try again later, or contact "
        "help@example.com if it keeps happening."
    )
    assert "help@example.com" not in _not_sent_message(self_hosted)  # type: ignore[arg-type]
