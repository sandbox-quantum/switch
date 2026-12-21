"""A link from a chat account to a Switch user waits for the account to confirm
it (CHOO-3881).

Against real Postgres and real stores, calling the route handlers directly:
what matters is which rows a request leaves behind, since a claim row is what
every owner check trusts.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.bridges.collaboration.models import KnownUserLabel
from switch_core.db.audit import AuditAction
from switch_core.db.models import (
    TENANT_ZERO_ID,
    AuditEvent,
    Client,
    CollaborationBridge,
    ExternalUser,
    ExternalUserClaim,
    OrganizationMember,
    TenantMember,
    User,
)
from switch_core.db.stores.collaboration_bridge_store import CollaborationBridgeStore
from switch_core.db.stores.external_user_store import (
    CodeNotAccepted,
    ExternalUserStore,
    NoSuchLink,
)
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway import collaborations
from switch_core.gateway.auth_routes import my_identities, my_pending_identities
from switch_core.gateway.collaborations import (
    _drop_older_link,
    cancel_identity_link_request,
    claim_bridge_identity,
    issue_identity_link_code,
    list_unconfirmed_identity_links,
    release_bridge_identity,
    require_identity_confirmation,
    verify_identity_with_session,
)
from switch_core.gateway.schemas import (
    ClaimIdentityRequest,
    RequireConfirmationRequest,
    UnconfirmedLinkRef,
    VerifyIdentitySessionRequest,
)
from switch_core.telemetry.attribution import chat_account_key
from switch_core.telemetry.pseudonyms import Pseudonyms
from tests.buddy_chat_rooms import BuddyChatBridges, bridge_of, chat_room, room_service
from tests.telemetry_records import recording_telemetry

_STORE = ExternalUserStore()
_STAND_IN = "stand-in"
_NOBODY = "U-nobody"


class _Adapter:
    persists_adapter_state = False

    def __init__(
        self,
        session_owner: str | Exception,
        meanwhile: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._session_owner = session_owner
        self._meanwhile = meanwhile

    async def account_unlinkable_reason(self, external_user_id: str) -> str | None:
        if external_user_id == _NOBODY:
            raise LookupError("No such account")
        return "Many people post as it." if external_user_id == _STAND_IN else None

    async def account_id_for_session(self, _token: str) -> str:
        if self._meanwhile is not None:
            await self._meanwhile()
        if isinstance(self._session_owner, Exception):
            raise self._session_owner
        return self._session_owner


class _Lifecycle:
    def __init__(self, adapter: _Adapter | None = None) -> None:
        self._adapter = adapter or _Adapter("U-ada")

    def link_code_instructions(
        self, bridge_type: str, _connection_config: object, code: str
    ) -> str:
        return f"On {bridge_type}, post `!link-account {code}`."

    def get_adapter(self, _bridge_id: str) -> _Adapter:
        return self._adapter


class _World:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        bridge_id: str,
        account: ExternalUser,
        ada: User,
        bob: User,
    ) -> None:
        self.session_factory = session_factory
        self.bridge_id = bridge_id
        self.account = account
        self.ada = ada
        self.bob = bob


async def _client(session: AsyncSession, client_type: str) -> str:
    client = Client(
        transport_user_id=f"@{client_type}-{uuid.uuid4().hex[:8]}:test",
        display_name=client_type,
        type=client_type,
    )
    session.add(client)
    await session.flush()
    return client.id


async def _member(session: AsyncSession, name: str) -> User:
    user = User(name=name, email=f"{name}-{uuid.uuid4().hex[:6]}@test", role="user")
    session.add(user)
    await session.flush()
    session.add(TenantMember(tenant_id=TENANT_ZERO_ID, user_id=user.id, role="member"))
    await session.flush()
    return user


@pytest.fixture
async def world(session_factory: async_sessionmaker[AsyncSession]) -> _World:
    async with session_factory() as session:
        bridge = CollaborationBridge(
            type="slack",
            display_name="Acme Slack",
            client_id=await _client(session, "bridge"),
            status="active",
        )
        session.add(bridge)
        await session.flush()
        account = ExternalUser(
            bridge_id=bridge.id,
            external_user_id="U-ada",
            external_username="ada",
            client_id=await _client(session, "external_user"),
        )
        session.add(account)
        for stand_in in (_STAND_IN,):
            session.add(
                ExternalUser(
                    bridge_id=bridge.id,
                    external_user_id=stand_in,
                    external_username="Group",
                    client_id=await _client(session, "external_user"),
                )
            )
        ada = await _member(session, "ada")
        bob = await _member(session, "bob")
        await session.commit()
        return _World(session_factory, bridge.id, account, ada, bob)


async def _claim(
    world: _World,
    caller: User,
    *,
    external_user_id: str = "U-ada",
    for_user: User | None = None,
    is_admin: bool = False,
    expects_confirmation: bool = True,
) -> object:
    async with world.session_factory() as session:
        return await claim_bridge_identity(
            world.bridge_id,
            ClaimIdentityRequest(
                external_user_id=external_user_id,
                username="ada",
                user_id=for_user.id if for_user is not None else None,
                expects_confirmation=expects_confirmation,
            ),
            session,
            CollaborationBridgeStore(),
            _STORE,
            UserStore(),
            _Lifecycle(),  # type: ignore[arg-type]
            caller,
            is_admin,
        )


async def _issue(world: _World, caller: User) -> object:
    async with world.session_factory() as session:
        return await issue_identity_link_code(
            world.bridge_id,
            world.account.id,
            session,
            CollaborationBridgeStore(),
            _STORE,
            _Lifecycle(),  # type: ignore[arg-type]
            caller,
        )


async def _verify(world: _World, caller: User, adapter: _Adapter | None) -> object:
    async with world.session_factory() as session:
        return await verify_identity_with_session(
            world.bridge_id,
            world.account.id,
            VerifyIdentitySessionRequest(token="session-token"),
            session,
            _STORE,
            UserStore(),
            _Lifecycle(adapter),  # type: ignore[arg-type]
            caller,
            False,
            CollaborationBridgeStore(),
        )


async def _claim_of(world: _World, user: User) -> ExternalUserClaim | None:
    async with world.session_factory() as session:
        return await _STORE.get_claim(session, world.account.id, user.id)


def _code_in(text: str) -> str:
    found = re.search(r"!link-account (\w{4}-\w{4})", text)
    assert found is not None, text
    return found.group(1)


class TestClaimWaitsForTheAccount:
    async def test_a_claim_for_yourself_comes_back_with_a_code(
        self, world: _World
    ) -> None:
        summary = await _claim(world, world.ada)

        request = summary.link_request  # type: ignore[attr-defined]
        assert request is not None
        assert request.user_id == world.ada.id
        assert request.code is not None
        assert request.code.instructions == (
            f"On slack, post `!link-account {request.code.code}`."
        )
        assert isinstance(request.code.expires_at, datetime)
        assert request.code.expires_in_seconds == 1800
        assert summary.claimed_by == []  # type: ignore[attr-defined]
        assert await _claim_of(world, world.ada) is None

    async def test_an_account_already_confirmed_needs_nothing(
        self, world: _World
    ) -> None:
        summary = await _claim(world, world.ada)
        code = summary.link_request.code.code  # type: ignore[attr-defined]
        async with world.session_factory() as session:
            assert await _STORE.redeem_link_code(
                session, world.account, code, UserStore()
            )
            await session.commit()

        again = await _claim(world, world.ada)

        assert again.link_request is None  # type: ignore[attr-defined]
        assert [
            (c.user_id, c.verified)
            for c in again.claimed_by  # type: ignore[attr-defined]
        ] == [(world.ada.id, True)]

    async def test_an_account_the_platform_has_never_heard_of_is_a_404(
        self, world: _World
    ) -> None:
        with pytest.raises(HTTPException) as refused:
            await _claim(world, world.ada, external_user_id=_NOBODY)

        assert refused.value.status_code == 404

    async def test_a_stand_in_account_cannot_be_linked(self, world: _World) -> None:
        with pytest.raises(HTTPException) as refused:
            await _claim(world, world.ada, external_user_id=_STAND_IN)

        assert refused.value.status_code == 409
        assert "Many people post as it." in refused.value.detail


class TestAConsoleFromBeforeConfirmation:
    """A Console from before confirmation leaves `expects_confirmation` out and
    ignores a claim's code, but shows a 409's detail in its link dialog."""

    async def test_it_is_shown_the_code_as_the_next_step(self, world: _World) -> None:
        with pytest.raises(HTTPException) as answered:
            await _claim(world, world.ada, expects_confirmation=False)

        assert answered.value.status_code == 409
        detail = answered.value.detail
        assert f"On slack, post !link-account {_code_in(detail)}." in detail
        assert "`" not in detail
        assert "30 minutes" in detail
        assert await _claim_of(world, world.ada) is None

    async def test_the_code_it_was_shown_confirms_the_link(self, world: _World) -> None:
        with pytest.raises(HTTPException) as answered:
            await _claim(world, world.ada, expects_confirmation=False)

        async with world.session_factory() as session:
            confirmed = await _STORE.redeem_link_code(
                session, world.account, _code_in(answered.value.detail), UserStore()
            )
            await session.commit()
        assert confirmed is not None
        assert confirmed.user_id == world.ada.id
        claim = await _claim_of(world, world.ada)
        assert claim is not None and claim.verified_at is not None

    async def test_an_account_already_confirmed_is_claimed_normally(
        self, world: _World
    ) -> None:
        summary = await _claim(world, world.ada)
        async with world.session_factory() as session:
            assert await _STORE.redeem_link_code(
                session,
                world.account,
                summary.link_request.code.code,  # type: ignore[attr-defined]
                UserStore(),
            )
            await session.commit()

        again = await _claim(world, world.ada, expects_confirmation=False)

        assert again.link_request is None  # type: ignore[attr-defined]
        assert [
            (c.user_id, c.verified)
            for c in again.claimed_by  # type: ignore[attr-defined]
        ] == [(world.ada.id, True)]

    async def test_an_admin_relinking_someone_already_confirmed_is_answered(
        self, world: _World
    ) -> None:
        summary = await _claim(world, world.ada)
        async with world.session_factory() as session:
            assert await _STORE.redeem_link_code(
                session,
                world.account,
                summary.link_request.code.code,  # type: ignore[attr-defined]
                UserStore(),
            )
            await session.commit()

        again = await _claim(
            world,
            world.bob,
            for_user=world.ada,
            is_admin=True,
            expects_confirmation=False,
        )

        assert again.link_request is None  # type: ignore[attr-defined]
        assert [
            (c.user_id, c.verified)
            for c in again.claimed_by  # type: ignore[attr-defined]
        ] == [(world.ada.id, True)]

    async def test_an_admin_linking_someone_else_is_told_to_update(
        self, world: _World
    ) -> None:
        # The code belongs to the person being linked, and this response would
        # show it to the admin instead.
        with pytest.raises(HTTPException) as refused:
            await _claim(
                world,
                world.bob,
                for_user=world.ada,
                is_admin=True,
                expects_confirmation=False,
            )

        assert refused.value.status_code == 409
        assert "Update Switch Console" in refused.value.detail
        async with world.session_factory() as session:
            assert (
                await _STORE.get_link_request(session, world.account.id, world.ada.id)
                is None
            )

    async def test_an_admin_linking_an_unseen_account_provisions_nothing(
        self, world: _World
    ) -> None:
        with pytest.raises(HTTPException) as refused:
            await _claim(
                world,
                world.bob,
                external_user_id="U-unseen",
                for_user=world.ada,
                is_admin=True,
                expects_confirmation=False,
            )

        assert refused.value.status_code == 409
        assert "Update Switch Console" in refused.value.detail
        async with world.session_factory() as session:
            provisioned = await session.scalar(
                select(ExternalUser).where(ExternalUser.external_user_id == "U-unseen")
            )
        assert provisioned is None


class TestIssuingACode:
    async def test_a_new_code_for_a_waiting_link(self, world: _World) -> None:
        first = await _claim(world, world.ada)

        code = await _issue(world, world.ada)

        assert code.code != first.link_request.code.code  # type: ignore[attr-defined]
        async with world.session_factory() as session:
            with pytest.raises(CodeNotAccepted):
                await _STORE.redeem_link_code(
                    session,
                    world.account,
                    first.link_request.code.code,  # type: ignore[attr-defined]
                    UserStore(),
                )
            assert await _STORE.redeem_link_code(
                session,
                world.account,
                code.code,  # type: ignore[attr-defined]
                UserStore(),
            )

    async def test_the_person_an_admin_linked_gets_the_code(
        self, world: _World
    ) -> None:
        await _claim(world, world.bob, for_user=world.ada, is_admin=True)

        code = await _issue(world, world.ada)

        async with world.session_factory() as session:
            confirmed = await _STORE.redeem_link_code(
                session,
                world.account,
                code.code,  # type: ignore[attr-defined]
                UserStore(),
            )
            assert confirmed is not None
            assert confirmed.user_id == world.ada.id

    async def test_nobody_gets_a_code_for_someone_elses_link(
        self, world: _World
    ) -> None:
        await _claim(world, world.ada)

        with pytest.raises(HTTPException) as refused:
            await _issue(world, world.bob)

        assert refused.value.status_code == 404

    async def test_a_link_from_before_confirmation_can_be_confirmed(
        self, world: _World
    ) -> None:
        async with world.session_factory() as session:
            session.add(
                ExternalUserClaim(
                    external_user_id=world.account.id, user_id=world.ada.id
                )
            )
            await session.commit()

        code = await _issue(world, world.ada)

        # Still trusted meanwhile, and verified once the code is posted.
        claim = await _claim_of(world, world.ada)
        assert claim is not None and claim.verified_at is None
        async with world.session_factory() as session:
            assert await _STORE.redeem_link_code(
                session,
                world.account,
                code.code,  # type: ignore[attr-defined]
                UserStore(),
            )
            await session.commit()
        claim = await _claim_of(world, world.ada)
        assert claim is not None and claim.verified_at is not None

    async def test_a_code_for_someone_since_removed_confirms_nothing(
        self, world: _World
    ) -> None:
        summary = await _claim(world, world.ada)
        async with world.session_factory() as session:
            await session.delete(
                await session.get(TenantMember, (TENANT_ZERO_ID, world.ada.id))
            )
            await session.commit()

        async with world.session_factory() as session:
            with pytest.raises(CodeNotAccepted):
                await _STORE.redeem_link_code(
                    session,
                    world.account,
                    summary.link_request.code.code,  # type: ignore[attr-defined]
                    UserStore(),
                )
        assert await _claim_of(world, world.ada) is None

    async def test_an_organization_admin_with_no_membership_can_confirm(
        self, world: _World
    ) -> None:
        # An org_admin stands in every workspace of their organization without
        # a membership row in it, and may be linked there; the code must not
        # then refuse them for want of the row.
        async with world.session_factory() as session:
            carol = User(
                name="carol", email=f"carol-{uuid.uuid4().hex[:6]}@test", role="user"
            )
            session.add(carol)
            await session.flush()
            session.add(
                OrganizationMember(
                    organization_id=TENANT_ZERO_ID, user_id=carol.id, role="org_admin"
                )
            )
            await session.commit()
        summary = await _claim(world, carol)

        async with world.session_factory() as session:
            assert await _STORE.redeem_link_code(
                session,
                world.account,
                summary.link_request.code.code,  # type: ignore[attr-defined]
                UserStore(),
            )
            await session.commit()
        assert await _claim_of(world, carol) is not None

    async def test_an_older_link_to_an_unlinkable_account_is_removed(
        self, world: _World
    ) -> None:
        # It could never be confirmed, and must not go on counting.
        async with world.session_factory() as session:
            stand_in = await _STORE.get_by_external_id(
                session, world.bridge_id, _STAND_IN
            )
            assert stand_in is not None
            session.add(
                ExternalUserClaim(external_user_id=stand_in.id, user_id=world.ada.id)
            )
            await session.commit()

        async with world.session_factory() as session:
            with pytest.raises(HTTPException) as refused:
                await issue_identity_link_code(
                    world.bridge_id,
                    stand_in.id,
                    session,
                    CollaborationBridgeStore(),
                    _STORE,
                    _Lifecycle(),  # type: ignore[arg-type]
                    world.ada,
                )

        assert refused.value.status_code == 409
        assert "Your earlier link to it has been removed." in refused.value.detail
        async with world.session_factory() as session:
            assert await _STORE.claimant_ids(session, stand_in.id) == []

    async def test_a_confirmed_link_needs_no_code(self, world: _World) -> None:
        summary = await _claim(world, world.ada)
        async with world.session_factory() as session:
            assert await _STORE.redeem_link_code(
                session,
                world.account,
                summary.link_request.code.code,  # type: ignore[attr-defined]
                UserStore(),
            )
            await session.commit()

        with pytest.raises(HTTPException) as refused:
            await _issue(world, world.ada)

        assert refused.value.status_code == 409


class TestVerifyingWithASession:
    async def test_the_accounts_own_session_confirms_the_link(
        self, world: _World
    ) -> None:
        await _claim(world, world.ada)

        summary = await _verify(world, world.ada, _Adapter("U-ada"))

        assert [
            (c.user_id, c.verified)
            for c in summary.claimed_by  # type: ignore[attr-defined]
        ] == [(world.ada.id, True)]

    async def test_a_confirmed_link_is_reported_with_both_ids(
        self, world: _World, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As the person, with the chat account's device beside their account,
        so Amplitude merges what that chat account did before into it."""
        telemetry, sink = recording_telemetry()
        monkeypatch.setattr(collaborations, "current_telemetry", lambda: telemetry)
        await _claim(world, world.ada)

        await _verify(world, world.ada, _Adapter("U-ada"))

        assert [e["method"] for e in sink.events("chat_account_linked")] == ["session"]
        (linked,) = [
            r for r in sink.sent if r.name == "switch_core.chat_account_linked"
        ]
        pseudonyms = Pseudonyms(bytes(32))
        assert linked.identity == {
            "user_id": pseudonyms.of(world.ada.id).user_id,
            "switch_trust.client_id": pseudonyms.chat_device_id(
                chat_account_key(world.bridge_id, "U-ada")
            ),
        }

    async def test_another_accounts_session_confirms_nothing(
        self, world: _World
    ) -> None:
        await _claim(world, world.ada)

        with pytest.raises(HTTPException) as refused:
            await _verify(world, world.ada, _Adapter("U-someone-else"))

        assert refused.value.status_code == 403
        assert await _claim_of(world, world.ada) is None

    async def test_a_rejected_session_confirms_nothing(self, world: _World) -> None:
        await _claim(world, world.ada)

        with pytest.raises(HTTPException) as refused:
            await _verify(world, world.ada, _Adapter(PermissionError("not accepted")))

        assert refused.value.status_code == 403
        assert await _claim_of(world, world.ada) is None

    async def test_a_platform_without_session_checks_says_so(
        self, world: _World
    ) -> None:
        await _claim(world, world.ada)

        with pytest.raises(HTTPException) as refused:
            await _verify(world, world.ada, _Adapter(NotImplementedError("no")))

        assert refused.value.status_code == 501

    async def test_a_link_cancelled_during_the_check_is_not_confirmed(
        self, world: _World
    ) -> None:
        await _claim(world, world.ada)

        async def cancel() -> None:
            async with world.session_factory() as session:
                await _STORE.release(session, world.account, world.ada.id)
                await session.commit()

        with pytest.raises(HTTPException) as refused:
            await _verify(world, world.ada, _Adapter("U-ada", meanwhile=cancel))

        assert refused.value.status_code == 409
        assert await _claim_of(world, world.ada) is None

    async def test_a_bots_own_session_cannot_confirm_a_link_to_it(
        self, world: _World
    ) -> None:
        # A session proves who holds the account, not that one person does:
        # a bot's token would otherwise confirm a link to the bot.
        async with world.session_factory() as session:
            stand_in = await _STORE.get_by_external_id(
                session, world.bridge_id, _STAND_IN
            )
            assert stand_in is not None
            await _STORE.request_link(
                session, stand_in, world.ada.id, requested_by_user_id=world.bob.id
            )
            await session.commit()

        async with world.session_factory() as session:
            with pytest.raises(HTTPException) as refused:
                await verify_identity_with_session(
                    world.bridge_id,
                    stand_in.id,
                    VerifyIdentitySessionRequest(token="bot-token"),
                    session,
                    _STORE,
                    UserStore(),
                    _Lifecycle(_Adapter(_STAND_IN)),  # type: ignore[arg-type]
                    world.ada,
                    False,
                    CollaborationBridgeStore(),
                )

        assert refused.value.status_code == 409
        async with world.session_factory() as session:
            assert await _STORE.claimant_ids(session, stand_in.id) == []
            # It could never be confirmed, so it does not wait.
            assert (
                await _STORE.get_link_request(session, stand_in.id, world.ada.id)
                is None
            )

    async def test_there_must_be_a_link_waiting(self, world: _World) -> None:
        with pytest.raises(HTTPException) as refused:
            await _verify(world, world.ada, _Adapter("U-ada"))

        assert refused.value.status_code == 404
        assert await _claim_of(world, world.ada) is None


class TestCancelling:
    async def test_unlinking_cancels_a_waiting_link(self, world: _World) -> None:
        summary = await _claim(world, world.ada)

        async with world.session_factory() as session:
            await release_bridge_identity(
                world.bridge_id,
                world.account.id,
                session,
                _STORE,
                UserStore(),
                world.ada,
                False,
                CollaborationBridgeStore(),
                room_service(world.session_factory, BuddyChatBridges()),
            )

        async with world.session_factory() as session:
            assert (
                await _STORE.get_link_request(session, world.account.id, world.ada.id)
                is None
            )
            with pytest.raises(CodeNotAccepted):
                await _STORE.redeem_link_code(
                    session,
                    world.account,
                    summary.link_request.code.code,  # type: ignore[attr-defined]
                    UserStore(),
                )

    async def test_cancelling_a_confirmation_keeps_an_older_link(
        self, world: _World
    ) -> None:
        async with world.session_factory() as session:
            session.add(
                ExternalUserClaim(
                    external_user_id=world.account.id, user_id=world.ada.id
                )
            )
            await session.commit()
        code = await _issue(world, world.ada)

        async with world.session_factory() as session:
            await cancel_identity_link_request(
                world.bridge_id,
                world.account.id,
                session,
                _STORE,
                UserStore(),
                world.ada,
                False,
                CollaborationBridgeStore(),
            )

        claim = await _claim_of(world, world.ada)
        assert claim is not None and claim.verified_at is None
        async with world.session_factory() as session:
            with pytest.raises(CodeNotAccepted):
                await _STORE.redeem_link_code(
                    session,
                    world.account,
                    code.code,  # type: ignore[attr-defined]
                    UserStore(),
                )

    async def test_cancelling_with_nothing_waiting_is_a_404(
        self, world: _World
    ) -> None:
        async with world.session_factory() as session:
            with pytest.raises(HTTPException) as refused:
                await cancel_identity_link_request(
                    world.bridge_id,
                    world.account.id,
                    session,
                    _STORE,
                    UserStore(),
                    world.ada,
                    False,
                    CollaborationBridgeStore(),
                )
        assert refused.value.status_code == 404

    async def test_cancelling_someone_elses_takes_an_admin(self, world: _World) -> None:
        await _claim(world, world.ada)

        async with world.session_factory() as session:
            with pytest.raises(HTTPException) as refused:
                await cancel_identity_link_request(
                    world.bridge_id,
                    world.account.id,
                    session,
                    _STORE,
                    UserStore(),
                    world.bob,
                    False,
                    CollaborationBridgeStore(),
                    user_id=world.ada.id,
                )
        assert refused.value.status_code == 403

    async def test_unlinking_a_link_that_never_counted_is_audited_as_a_cancel(
        self, world: _World
    ) -> None:
        await _claim(world, world.ada)

        async with world.session_factory() as session:
            await release_bridge_identity(
                world.bridge_id,
                world.account.id,
                session,
                _STORE,
                UserStore(),
                world.ada,
                False,
                CollaborationBridgeStore(),
                room_service(world.session_factory, BuddyChatBridges()),
            )

        async with world.session_factory() as session:
            actions = list(
                await session.scalars(
                    select(AuditEvent.action).where(
                        AuditEvent.target_id == world.account.id
                    )
                )
            )
        assert AuditAction.BRIDGE_IDENTITY_LINK_CANCELLED in actions
        assert AuditAction.BRIDGE_IDENTITY_RELEASED not in actions

    async def test_unlinking_nothing_is_a_404(self, world: _World) -> None:
        async with world.session_factory() as session:
            with pytest.raises(HTTPException) as refused:
                await release_bridge_identity(
                    world.bridge_id,
                    world.account.id,
                    session,
                    _STORE,
                    UserStore(),
                    world.ada,
                    False,
                    CollaborationBridgeStore(),
                    room_service(world.session_factory, BuddyChatBridges()),
                )
        assert refused.value.status_code == 404


class TestUnlinkingLetsTheBuddyChatGo:
    async def _unlink_with_a_buddy_chat(
        self, world: _World
    ) -> tuple[str, BuddyChatBridges]:
        async with world.session_factory() as session:
            room_id = await chat_room(
                session,
                bridge_id=world.bridge_id,
                owner_id=world.ada.id,
                chat_client_id=world.account.client_id,
                channel_type="direct",
            )
            await session.commit()
        bridges = BuddyChatBridges()
        async with world.session_factory() as session:
            await release_bridge_identity(
                world.bridge_id,
                world.account.id,
                session,
                _STORE,
                UserStore(),
                world.ada,
                False,
                CollaborationBridgeStore(),
                room_service(world.session_factory, bridges),
            )
        return room_id, bridges

    async def test_unlinking_lets_the_chat_go_at_once(self, world: _World) -> None:
        async with world.session_factory() as session:
            session.add(
                ExternalUserClaim(
                    external_user_id=world.account.id,
                    user_id=world.ada.id,
                    verified_at=datetime.now(UTC),
                )
            )
            await session.commit()

        room_id, bridges = await self._unlink_with_a_buddy_chat(world)

        async with world.session_factory() as session:
            assert await bridge_of(session, room_id) is None
        assert bridges.unmapped == [room_id]
        assert bridges.changed == [world.bridge_id]

    async def test_cancelling_a_waiting_link_lets_nothing_go(
        self, world: _World
    ) -> None:
        await _claim(world, world.ada)

        room_id, bridges = await self._unlink_with_a_buddy_chat(world)

        async with world.session_factory() as session:
            assert await bridge_of(session, room_id) == world.bridge_id
        assert bridges.changed == []


class _NoBridges:
    """No bridge running: accounts are named by their stored handle."""

    def get_adapter(self, _bridge_id: str) -> None:
        return None


_NO_BRIDGES = _NoBridges()


class _MadeUpHandles:
    """A running bridge whose accounts have no handle of their own (a
    Telegram account without a username)."""

    def get_adapter(self, _bridge_id: str) -> object:
        return self

    def known_user_label(
        self, _external_user_id: str, _username: str
    ) -> KnownUserLabel:
        return KnownUserLabel(display_name="Ada L", has_handle=False)


class TestListingYourLinks:
    async def test_an_account_without_a_handle_is_listed_by_its_name(
        self, world: _World
    ) -> None:
        """The list Console names your accounts from carries the name the
        bridge gives each, so a made-up Telegram handle is not shown."""
        async with world.session_factory() as session:
            session.add(
                ExternalUserClaim(
                    external_user_id=world.account.id, user_id=world.ada.id
                )
            )
            await session.commit()
        await _claim(world, world.bob, for_user=world.ada, is_admin=True)

        async with world.session_factory() as session:
            linked = await my_identities(
                session, _STORE, CollaborationBridgeStore(), world.ada, _MadeUpHandles()
            )
            stopped = await my_identities(
                session, _STORE, CollaborationBridgeStore(), world.ada, _NO_BRIDGES
            )

        assert [(i.external_display_name, i.has_handle) for i in linked] == [
            ("Ada L", False)
        ]
        assert [(i.external_display_name, i.has_handle) for i in stopped] == [
            (world.account.external_username, True)
        ]

    async def test_a_waiting_link_is_listed_apart_from_the_ones_that_count(
        self, world: _World
    ) -> None:
        await _claim(world, world.bob, for_user=world.ada, is_admin=True)

        async with world.session_factory() as session:
            linked = await my_identities(
                session, _STORE, CollaborationBridgeStore(), world.ada, _NO_BRIDGES
            )
            pending = await my_pending_identities(
                session,
                _STORE,
                CollaborationBridgeStore(),
                UserStore(),
                world.ada,
                _NO_BRIDGES,
            )

        assert linked == []
        assert [
            (p.id, p.bridge_display_name, p.requested_by_name, p.code_expires_at)
            for p in pending
        ] == [(world.account.id, "Acme Slack", "bob", None)]

    async def test_a_link_says_whether_it_was_confirmed(self, world: _World) -> None:
        async with world.session_factory() as session:
            session.add(
                ExternalUserClaim(
                    external_user_id=world.account.id, user_id=world.ada.id
                )
            )
            await session.commit()

        async with world.session_factory() as session:
            linked = await my_identities(
                session, _STORE, CollaborationBridgeStore(), world.ada, _NO_BRIDGES
            )
            pending = await my_pending_identities(
                session,
                _STORE,
                CollaborationBridgeStore(),
                UserStore(),
                world.ada,
                _NO_BRIDGES,
            )

        assert [(i.id, i.verified) for i in linked] == [(world.account.id, False)]
        assert pending == []

    async def test_a_link_says_when_it_started_counting(self, world: _World) -> None:
        await _claim(world, world.ada)
        await _verify(world, world.ada, _Adapter("U-ada"))
        async with world.session_factory() as session:
            confirmed = await _STORE.get_claim(session, world.account.id, world.ada.id)
            linked = await my_identities(
                session, _STORE, CollaborationBridgeStore(), world.ada, _NO_BRIDGES
            )

        assert confirmed is not None
        assert [(i.verified, i.linked_at) for i in linked] == [
            (True, confirmed.created_at)
        ]

    async def test_confirming_an_old_link_keeps_when_it_started_counting(
        self, world: _World
    ) -> None:
        started = datetime.fromisoformat("2026-01-14T09:00:00+00:00")
        async with world.session_factory() as session:
            session.add(
                ExternalUserClaim(
                    external_user_id=world.account.id,
                    user_id=world.ada.id,
                    created_at=started,
                )
            )
            await session.commit()
        await _issue(world, world.ada)
        await _verify(world, world.ada, _Adapter("U-ada"))

        async with world.session_factory() as session:
            linked = await my_identities(
                session, _STORE, CollaborationBridgeStore(), world.ada, _NO_BRIDGES
            )

        assert [(i.verified, i.linked_at) for i in linked] == [(True, started)]

    async def test_an_old_link_says_while_a_confirmation_waits_for_it(
        self, world: _World
    ) -> None:
        async with world.session_factory() as session:
            session.add(
                ExternalUserClaim(
                    external_user_id=world.account.id, user_id=world.ada.id
                )
            )
            await session.commit()

        async def waiting() -> list[bool]:
            async with world.session_factory() as session:
                linked = await my_identities(
                    session, _STORE, CollaborationBridgeStore(), world.ada, _NO_BRIDGES
                )
            return [i.awaiting_confirmation for i in linked]

        assert await waiting() == [False]
        await _issue(world, world.ada)
        assert await waiting() == [True]
        async with world.session_factory() as session:
            await _STORE.cancel_link_request(session, world.account, world.ada.id)
            await session.commit()
        # The request went (a wrong number tapped, say) and the link stayed.
        assert await waiting() == [False]

    async def test_confirming_an_old_link_does_not_list_it_as_waiting(
        self, world: _World
    ) -> None:
        async with world.session_factory() as session:
            session.add(
                ExternalUserClaim(
                    external_user_id=world.account.id, user_id=world.ada.id
                )
            )
            await session.commit()
        await _issue(world, world.ada)

        async with world.session_factory() as session:
            pending = await my_pending_identities(
                session,
                _STORE,
                CollaborationBridgeStore(),
                UserStore(),
                world.ada,
                _NO_BRIDGES,
            )

        assert pending == []


class TestRequiringConfirmationForOlderLinks:
    """An admin can stop trusting the links made before links needed
    confirming, until each owner confirms theirs."""

    async def _older_link(self, world: _World, user: User) -> None:
        async with world.session_factory() as session:
            session.add(
                ExternalUserClaim(external_user_id=world.account.id, user_id=user.id)
            )
            await session.commit()

    async def _list(self, world: _World) -> list[object]:
        async with world.session_factory() as session:
            return list(
                await list_unconfirmed_identity_links(
                    world.bridge_id,
                    session,
                    CollaborationBridgeStore(),
                    _STORE,
                    UserStore(),
                    world.bob,
                )
            )

    async def _require(
        self, world: _World, links: list[UnconfirmedLinkRef] | None = None
    ) -> int:
        """Run it as an admin would: on the links the list showed them,
        unless the test names others."""
        if links is None:
            links = [
                UnconfirmedLinkRef(id=link.id, user_id=link.user_id)  # type: ignore[attr-defined]
                for link in await self._list(world)
            ]
        async with world.session_factory() as session:
            result = await require_identity_confirmation(
                world.bridge_id,
                RequireConfirmationRequest(links=links),
                session,
                CollaborationBridgeStore(),
                _STORE,
                world.bob,
            )
        return result.moved

    async def test_the_older_links_are_listed(self, world: _World) -> None:
        await self._older_link(world, world.ada)

        [link] = await self._list(world)

        assert (link.id, link.user_id, link.user_name, link.external_username) == (  # type: ignore[attr-defined]
            world.account.id,
            world.ada.id,
            "ada",
            "ada",
        )

    async def test_an_older_link_stops_counting_until_its_owner_confirms_it(
        self, world: _World
    ) -> None:
        await self._older_link(world, world.ada)

        assert await self._require(world) == 1

        assert await _claim_of(world, world.ada) is None
        async with world.session_factory() as session:
            assert await _STORE.claimant_ids(session, world.account.id) == []
            pending = await my_pending_identities(
                session,
                _STORE,
                CollaborationBridgeStore(),
                UserStore(),
                world.ada,
                _NO_BRIDGES,
            )
        assert [(p.id, p.requested_by_name) for p in pending] == [
            (world.account.id, "bob")
        ]
        # Confirmed the usual way, it counts again, now verified.
        code = await _issue(world, world.ada)
        async with world.session_factory() as session:
            assert await _STORE.redeem_link_code(
                session,
                world.account,
                code.code,  # type: ignore[attr-defined]
                UserStore(),
            )
            await session.commit()
        claim = await _claim_of(world, world.ada)
        assert claim is not None and claim.verified_at is not None

    async def test_a_confirmed_link_is_untouched(self, world: _World) -> None:
        summary = await _claim(world, world.ada)
        async with world.session_factory() as session:
            assert await _STORE.redeem_link_code(
                session,
                world.account,
                summary.link_request.code.code,  # type: ignore[attr-defined]
                UserStore(),
            )
            await session.commit()

        assert await self._require(world) == 0
        assert await self._list(world) == []
        claim = await _claim_of(world, world.ada)
        assert claim is not None and claim.verified_at is not None

    async def test_a_code_already_on_its_way_still_works(self, world: _World) -> None:
        await self._older_link(world, world.ada)
        code = await _issue(world, world.ada)

        assert await self._require(world) == 1

        async with world.session_factory() as session:
            assert await _STORE.redeem_link_code(
                session,
                world.account,
                code.code,  # type: ignore[attr-defined]
                UserStore(),
            )

    async def test_only_the_links_the_admin_was_shown_are_moved(
        self, world: _World
    ) -> None:
        # Someone else's older link that appeared after the admin looked is
        # left alone: they agreed to demote the people they were shown.
        await self._older_link(world, world.ada)
        shown = [
            UnconfirmedLinkRef(id=link.id, user_id=link.user_id)  # type: ignore[attr-defined]
            for link in await self._list(world)
        ]
        await self._older_link(world, world.bob)

        assert await self._require(world, shown) == 1

        assert await _claim_of(world, world.ada) is None
        assert await _claim_of(world, world.bob) is not None

    async def test_running_it_again_moves_nothing(self, world: _World) -> None:
        await self._older_link(world, world.ada)
        shown = [
            UnconfirmedLinkRef(id=link.id, user_id=link.user_id)  # type: ignore[attr-defined]
            for link in await self._list(world)
        ]

        assert await self._require(world, shown) == 1
        assert await self._require(world, shown) == 0

    async def test_another_bridges_older_links_are_untouched(
        self, world: _World
    ) -> None:
        async with world.session_factory() as session:
            other = CollaborationBridge(
                type="slack",
                display_name="Other Slack",
                client_id=await _client(session, "bridge"),
                status="active",
            )
            session.add(other)
            await session.flush()
            elsewhere = ExternalUser(
                bridge_id=other.id,
                external_user_id="U-ada-elsewhere",
                external_username="ada",
                client_id=await _client(session, "external_user"),
            )
            session.add(elsewhere)
            await session.flush()
            session.add(
                ExternalUserClaim(external_user_id=elsewhere.id, user_id=world.ada.id)
            )
            await session.commit()

        assert await self._require(world) == 0

        async with world.session_factory() as session:
            assert await _STORE.claimant_ids(session, elsewhere.id) == [world.ada.id]

    async def test_it_is_audited(self, world: _World) -> None:
        await self._older_link(world, world.ada)

        await self._require(world)

        async with world.session_factory() as session:
            event = await session.scalar(
                select(AuditEvent).where(
                    AuditEvent.action
                    == AuditAction.BRIDGE_IDENTITY_CONFIRMATION_REQUIRED
                )
            )
        assert event is not None
        assert event.actor_user_id == world.bob.id
        assert event.details == {"moved": 1}


class _ReleasedMeanwhile:
    """A store whose claim was unlinked between being read and released."""

    async def get_claim(self, *_args: object) -> object:
        return SimpleNamespace(verified_at=None)

    async def release(self, *_args: object) -> object:
        raise NoSuchLink("gone")


async def test_an_older_link_unlinked_meanwhile_is_not_an_error() -> None:
    assert (
        await _drop_older_link(
            object(),  # type: ignore[arg-type]
            _ReleasedMeanwhile(),  # type: ignore[arg-type]
            SimpleNamespace(id="ext-1", tenant_id="t"),  # type: ignore[arg-type]
            "u-1",
            "b-1",
        )
        is False
    )
