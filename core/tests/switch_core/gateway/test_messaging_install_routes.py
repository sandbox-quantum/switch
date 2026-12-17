"""Who may do what with an installed messaging app.

An OAuth install creates a connection, which is the deployment operator's, and
every route keeps exactly the operator check it had. A claim-based platform
(Telegram) is different in one respect: one chat is a room, not a connection.
So an admin connects the first chat — which turns the platform on for the
organisation — and after that members connect and disconnect chats, while
removing all of them is an admin's again. A linked platform (Signal) is an
admin's throughout, like OAuth.

The routes are called directly with a fake service: the rules here are about
the caller, and the service's own behaviour is tested against Postgres
elsewhere.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException, Response
from sqlalchemy.orm import Session

from switch_core.bridges.collaboration.device_links import (
    LinkBusy,
    LinkConfirmation,
    LinkedAccount,
    LinkNotFound,
    LinkRateLimited,
    LinkRefused,
    LinkStarted,
    LinkTarget,
    LinkUnreachable,
    LinkView,
    OwnConnection,
    OwnDaemon,
)
from switch_core.bridges.collaboration.install import MessagingInstallError
from switch_core.bridges.collaboration.install_service import ClaimLink
from switch_core.db.models import User
from switch_core.gateway.messaging_installs import (
    LinkStart,
    OwnDaemonBody,
    begin_claim,
    begin_install,
    begin_link,
    cancel_link,
    disconnect_install,
    installable_platforms,
    list_installs,
    read_link,
)
from switch_core.tenant_context import tenant_scope

_TENANT = "00000000-0000-0000-0000-00000000000a"


def _install(install_id: str, platform: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=install_id,
        tenant_id=_TENANT,
        platform=platform,
        external_workspace_id=f"ws-{install_id}",
        status="active",
        scopes="",
        bridge_id="b1",
        installed_at="2026-09-28T00:00:00Z",
        ended_at=None,
    )


def _room(
    *, owner_id: str | None = None, read: str = "public", write: str = "public"
) -> SimpleNamespace:
    return SimpleNamespace(
        id="r-news",
        owner_id=owner_id,
        read_visibility=read,
        write_visibility=write,
        channel_type=None,
        external_channel_id=None,
    )


@dataclass
class _Service:
    connected: bool = False
    not_ready: bool = False
    installs: list[SimpleNamespace] = field(
        default_factory=lambda: [_install("s1", "slack"), _install("t1", "telegram")]
    )
    disconnected: list[str] = field(default_factory=list)
    # The chat's room is the member's own, who may change it.
    rooms: dict[str, SimpleNamespace] = field(
        default_factory=lambda: {"t1": _room(owner_id="u-user")}
    )
    # What disconnecting leaves behind, by platform.
    left: dict[str, str] = field(default_factory=dict)

    def platforms(self) -> list[str]:
        return ["signal", "slack", "telegram"]

    def left_behind(self, platform: str) -> str | None:
        return self.left.get(platform)

    def installer(self, platform: str) -> Any:
        if platform not in self.platforms():
            raise MessagingInstallError(f"no {platform} app")
        return SimpleNamespace(
            installs_by_claim=platform == "telegram",
            installs_by_link=platform == "signal",
        )

    async def platform_connected(self, session: Any, *, platform: str) -> bool:
        return self.connected

    async def begin_claim(
        self, session: Any, *, platform: str, user_id: str
    ) -> ClaimLink:
        if self.not_ready:
            raise MessagingInstallError("the bot has not connected yet")
        return ClaimLink(
            url="https://t.me/switch_app_bot?startgroup=c1code",
            code="c1code",
            bot_handle="@switch_app_bot",
        )

    async def begin(self, session: Any, *, platform: str, user_id: str) -> str:
        return f"https://{platform}.example/authorize"

    async def list_installs(self, session: Any) -> list[SimpleNamespace]:
        return self.installs

    async def install_names(self, session: Any) -> dict[str, str]:
        return {"t1": "Telegram: news"}

    async def chat_rooms(self, session: Any) -> dict[str, SimpleNamespace]:
        return self.rooms

    async def install_platform(self, session: Any, *, install_id: str) -> str:
        return next(i.platform for i in self.installs if i.id == install_id)

    async def disconnect(self, *, tenant_id: str, install_id: str) -> SimpleNamespace:
        """Ended, a chat lets go of its room, as `chat_rooms` then says."""
        self.disconnected.append(install_id)
        self.rooms.pop(install_id, None)
        return next(i for i in self.installs if i.id == install_id)


@dataclass
class _Lifecycle:
    """The adapters registered: Signal's only while its feature flag is on."""

    offered: set[str] = field(default_factory=lambda: {"signal", "slack", "telegram"})

    def adapter_class(self, platform: str) -> type | None:
        return object if platform in self.offered else None


_EXPIRES = datetime(2026, 1, 1, tzinfo=UTC)


@dataclass
class _Links:
    """A link flow that answers with whatever it was told to."""

    refusal: Exception | None = None
    started: list[tuple[str, str, LinkTarget]] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)

    async def start(
        self, *, tenant_id: str, user_id: str, target: LinkTarget
    ) -> LinkStarted:
        if self.refusal is not None:
            raise self.refusal
        self.started.append((tenant_id, user_id, target))
        return LinkStarted(
            id="f1", status="waiting_for_scan", qr_svg="<svg/>", expires_at=_EXPIRES
        )

    async def read(self, *, tenant_id: str, flow_id: str) -> LinkView:
        if flow_id != "f1":
            raise LinkNotFound(f"No link {flow_id}")
        return LinkView(
            id="f1",
            status="linked",
            expires_at=_EXPIRES,
            error=None,
            account=LinkedAccount(number="+15550100", aci="aci-1"),
            bridge_id="b1",
            confirmation=LinkConfirmation(code="123456", confirmed=False),
        )

    async def cancel(self, *, tenant_id: str, flow_id: str) -> None:
        if flow_id != "f1":
            raise LinkNotFound(f"No link {flow_id}")
        self.cancelled.append(flow_id)


@dataclass
class _Rooms:
    """The rooms the caller takes part in, of those they are asked about."""

    involved: set[str] = field(default_factory=set)

    async def involved_room_ids(
        self, session: Any, user_id: str, room_ids: set[str]
    ) -> set[str]:
        return self.involved & set(room_ids)


class _Session:
    """Collects what the routes add, which is only ever their audit events."""

    def __init__(self) -> None:
        self.added: list[Any] = []
        # The audit helpers hand each event to the security stream through
        # the session's transaction events; one that never commits writes
        # nothing.
        self.sync_session = Session()
        self.sync_session.begin()

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    def audited(self) -> list[tuple[str, str | None]]:
        return [(event.action, event.target_id) for event in self.added]


def _user(role: str = "user") -> User:
    return User(id=f"u-{role}", name=role, email=f"{role}@example.test", role=role)


class TestWhatIsOffered:
    async def test_a_tenant_admin_sees_oauth_platforms_and_claimable_ones(self) -> None:
        offered = await installable_platforms(
            _Session(),
            _Service(connected=False),
            _Lifecycle(),
            True,  # type: ignore[arg-type]
        )
        assert offered.platforms == ["slack"]
        (telegram,) = offered.claimable
        assert telegram.can_add_chat
        assert offered.linkable == ["signal"]

    async def test_a_member_is_offered_no_oauth_install(self) -> None:
        offered = await installable_platforms(
            _Session(),
            _Service(connected=True),
            _Lifecycle(),
            False,  # type: ignore[arg-type]
        )
        assert offered.platforms == []
        assert offered.linkable == []

    async def test_a_member_may_add_a_chat_once_it_is_connected(self) -> None:
        offered = await installable_platforms(
            _Session(),
            _Service(connected=True),
            _Lifecycle(),
            False,  # type: ignore[arg-type]
        )
        (telegram,) = offered.claimable
        assert telegram.can_add_chat

    async def test_a_member_may_not_turn_it_on(self) -> None:
        offered = await installable_platforms(
            _Session(),
            _Service(connected=False),
            _Lifecycle(),
            False,  # type: ignore[arg-type]
        )
        (telegram,) = offered.claimable
        assert not telegram.can_add_chat

    async def test_a_linked_platform_behind_a_flag_that_is_off_is_not_offered(
        self,
    ) -> None:
        offered = await installable_platforms(
            _Session(),
            _Service(),
            _Lifecycle(offered={"slack", "telegram"}),
            True,  # type: ignore[arg-type]
        )
        assert offered.linkable == []
        assert offered.platforms == ["slack"]


class TestClaimLinks:
    async def test_a_member_gets_a_link_once_it_is_connected(self) -> None:
        session = _Session()
        with tenant_scope(_TENANT):
            started = await begin_claim(
                "telegram",
                session,  # type: ignore[arg-type]
                _Service(connected=True),  # type: ignore[arg-type]
                _user(),
                False,
            )
        assert started.url.startswith("https://t.me/")
        assert started.code == "c1code"
        assert started.bot_handle == "@switch_app_bot"
        assert session.audited() == [("messaging_install.started", None)]

    async def test_a_member_cannot_turn_it_on(self) -> None:
        with pytest.raises(HTTPException) as refused:
            await begin_claim(
                "telegram",
                _Session(),
                _Service(connected=False),
                _user(),
                False,  # type: ignore[arg-type]
            )
        assert refused.value.status_code == 403

    async def test_an_admin_can(self) -> None:
        with tenant_scope(_TENANT):
            started = await begin_claim(
                "telegram",
                _Session(),  # type: ignore[arg-type]
                _Service(connected=False),  # type: ignore[arg-type]
                _user(),
                True,
            )
        assert started.code == "c1code"

    async def test_an_oauth_platform_has_no_claim_link(self) -> None:
        with pytest.raises(HTTPException) as refused:
            await begin_claim(
                "slack",
                _Session(),
                _Service(),
                _user("admin"),
                True,  # type: ignore[arg-type]
            )
        assert refused.value.status_code == 404

    async def test_no_link_before_the_bot_has_connected(self) -> None:
        with pytest.raises(HTTPException) as refused:
            await begin_claim(
                "telegram",
                _Session(),  # type: ignore[arg-type]
                _Service(connected=True, not_ready=True),  # type: ignore[arg-type]
                _user(),
                False,
            )
        assert refused.value.status_code == 503


class TestOAuthIsATenantAdmins:
    async def test_a_tenant_admin_can(self) -> None:
        with tenant_scope(_TENANT):
            started = await begin_install(
                "slack",
                _Session(),  # type: ignore[arg-type]
                _Service(),  # type: ignore[arg-type]
                _user(),
                True,
            )
        assert started.authorize_url == "https://slack.example/authorize"

    async def test_a_member_cannot_disconnect_an_oauth_install(self) -> None:
        service = _Service()
        with tenant_scope(_TENANT), pytest.raises(HTTPException) as refused:
            await disconnect_install("s1", _Session(), service, _user(), False)  # type: ignore[arg-type]
        assert refused.value.status_code == 403
        assert service.disconnected == []

    async def test_what_disconnecting_left_behind_is_said(self) -> None:
        service = _Service(
            installs=[_install("g1", "signal")],
            left={"signal": "Switch's copy of the account was not deleted."},
        )
        with tenant_scope(_TENANT):
            ended = await disconnect_install("g1", _Session(), service, _user(), True)  # type: ignore[arg-type]
        assert service.disconnected == ["g1"]
        assert ended.left_behind == "Switch's copy of the account was not deleted."


class TestChats:
    async def test_a_member_sees_only_the_chats(self) -> None:
        listed = await list_installs(_Session(), _Service(), _Rooms(), _user(), False)  # type: ignore[arg-type]
        assert [i.platform for i in listed.installs] == ["telegram"]

    async def test_a_tenant_admin_sees_everything(self) -> None:
        listed = await list_installs(_Session(), _Service(), _Rooms(), _user(), True)  # type: ignore[arg-type]
        assert [i.platform for i in listed.installs] == ["slack", "telegram"]

    async def test_each_is_listed_by_the_name_it_still_has(self) -> None:
        listed = await list_installs(_Session(), _Service(), _Rooms(), _user(), True)  # type: ignore[arg-type]
        assert [(i.id, i.name) for i in listed.installs] == [
            ("s1", None),
            ("t1", "Telegram: news"),
        ]

    async def test_a_member_disconnects_one_chat(self) -> None:
        service = _Service()
        session = _Session()
        with tenant_scope(_TENANT):
            await disconnect_install("t1", session, service, _user(), False)  # type: ignore[arg-type]
        assert service.disconnected == ["t1"]
        assert session.audited() == [("messaging_install.disconnected", "t1")]


class TestPrivateRooms:
    """A chat is a room, so a room made private takes its chat with it: a
    member who cannot read it does not see the chat, and one who cannot write
    to it cannot disconnect it — the check moving the room onto another bridge
    makes."""

    async def test_a_member_does_not_see_a_chat_whose_room_they_cannot_read(
        self,
    ) -> None:
        service = _Service(rooms={"t1": _room(read="private", write="private")})
        listed = await list_installs(_Session(), service, _Rooms(), _user(), False)  # type: ignore[arg-type]
        assert listed.installs == []

    async def test_its_owner_does(self) -> None:
        service = _Service(
            rooms={"t1": _room(owner_id="u-user", read="private", write="private")}
        )
        listed = await list_installs(_Session(), service, _Rooms(), _user(), False)  # type: ignore[arg-type]
        assert [i.id for i in listed.installs] == ["t1"]

    async def test_an_admin_sees_the_chat_but_not_its_rooms_name(self) -> None:
        """An admin sees every chat, to disconnect it, but administering the
        workspace shows nobody a private room's name."""
        service = _Service(rooms={"t1": _room(read="private", write="private")})
        listed = await list_installs(_Session(), service, _Rooms(), _user(), True)  # type: ignore[arg-type]
        [chat] = [i for i in listed.installs if i.id == "t1"]
        assert (chat.name, chat.can_disconnect) == (None, True)

    async def test_an_admin_in_the_private_room_sees_its_name(self) -> None:
        service = _Service(rooms={"t1": _room(read="private", write="private")})
        listed = await list_installs(
            _Session(),  # type: ignore[arg-type]
            service,  # type: ignore[arg-type]
            _Rooms(involved={"r-news"}),  # type: ignore[arg-type]
            _user(),
            True,
        )
        [chat] = [i for i in listed.installs if i.id == "t1"]
        assert chat.name == "Telegram: news"

    async def test_a_member_in_the_private_room_sees_its_chat(self) -> None:
        service = _Service(rooms={"t1": _room(read="private", write="private")})
        listed = await list_installs(
            _Session(),  # type: ignore[arg-type]
            service,  # type: ignore[arg-type]
            _Rooms(involved={"r-news"}),  # type: ignore[arg-type]
            _user(),
            False,
        )
        assert [(i.id, i.name) for i in listed.installs] == [("t1", "Telegram: news")]

    async def test_the_operator_sees_its_rooms_name(self) -> None:
        service = _Service(rooms={"t1": _room(read="private", write="private")})
        listed = await list_installs(
            _Session(), service, _Rooms(), _user("admin"), True
        )  # type: ignore[arg-type]
        [chat] = [i for i in listed.installs if i.id == "t1"]
        assert chat.name == "Telegram: news"

    async def test_a_member_cannot_disconnect_a_chat_whose_room_they_cannot_change(
        self,
    ) -> None:
        service = _Service(rooms={"t1": _room(write="private")})
        with tenant_scope(_TENANT), pytest.raises(HTTPException) as refused:
            await disconnect_install("t1", _Session(), service, _user(), False)  # type: ignore[arg-type]
        assert refused.value.status_code == 403
        assert service.disconnected == []

    async def test_an_admin_can(self) -> None:
        service = _Service(rooms={"t1": _room(read="private", write="private")})
        with tenant_scope(_TENANT):
            ended = await disconnect_install("t1", _Session(), service, _user(), True)  # type: ignore[arg-type]
        assert service.disconnected == ["t1"]
        assert ended.left_behind is None

    async def test_a_chat_whose_room_is_gone_is_not_a_members(self) -> None:
        """No room's permissions cover it any more, so the tenant's admins
        decide."""
        service = _Service(rooms={})
        with tenant_scope(_TENANT), pytest.raises(HTTPException) as refused:
            await disconnect_install("t1", _Session(), service, _user(), False)  # type: ignore[arg-type]
        assert refused.value.status_code == 403
        assert service.disconnected == []

    async def test_an_admin_can_disconnect_a_chat_whose_room_is_gone(self) -> None:
        service = _Service(rooms={})
        with tenant_scope(_TENANT):
            await disconnect_install("t1", _Session(), service, _user(), True)  # type: ignore[arg-type]
        assert service.disconnected == ["t1"]


class TestWhatTheCallerMayDisconnect:
    """Each listed install says whether the caller may disconnect it, by the
    rule `disconnect_install` enforces."""

    @pytest.mark.parametrize(
        ("rooms", "admin", "expected"),
        [
            # A chat whose room the caller owns; an OAuth install is an
            # admin's alone.
            ({"t1": _room(owner_id="u-user")}, False, {"t1": True}),
            ({"t1": _room()}, True, {"s1": True, "t1": True}),
            # Readable, but not theirs to change, even when everyone could
            # once write to it.
            ({"t1": _room(write="private")}, False, {"t1": False}),
            ({"t1": _room(write="public")}, False, {"t1": False}),
            # Its room is gone, so it is the tenant's admins' again.
            ({}, False, {"t1": False}),
            ({}, True, {"s1": True, "t1": True}),
        ],
    )
    async def test_each_install_says_whether_the_caller_may_disconnect_it(
        self,
        rooms: dict[str, SimpleNamespace],
        admin: bool,
        expected: dict[str, bool],
    ) -> None:
        listed = await list_installs(
            _Session(),  # type: ignore[arg-type]
            _Service(rooms=rooms),  # type: ignore[arg-type]
            _Rooms(),  # type: ignore[arg-type]
            _user(),
            admin,
        )
        assert {i.id: i.can_disconnect for i in listed.installs} == expected

    async def test_an_ended_install_says_so_by_its_status_not_its_flag(self) -> None:
        """Disconnecting it again answers it as it is, so the flag stays the
        rule the route enforces."""
        ended = _install("s1", "slack")
        ended.status = "disconnected"
        listed = await list_installs(
            _Session(),  # type: ignore[arg-type]
            _Service(installs=[ended]),  # type: ignore[arg-type]
            _Rooms(),  # type: ignore[arg-type]
            _user(),
            True,
        )
        assert [(i.status, i.can_disconnect) for i in listed.installs] == [
            ("disconnected", True)
        ]

    @pytest.mark.parametrize(("admin", "expected"), [(False, False), (True, True)])
    async def test_a_disconnected_chat_is_an_admins_once_its_room_is_let_go(
        self, admin: bool, expected: bool
    ) -> None:
        with tenant_scope(_TENANT):
            ended = await disconnect_install(
                "t1",
                _Session(),  # type: ignore[arg-type]
                _Service(),  # type: ignore[arg-type]
                _user(),
                admin,
            )
        assert ended.can_disconnect is expected


class TestDeviceLinks:
    async def _start(
        self,
        links: _Links,
        *,
        body: LinkStart | None = None,
        is_admin: bool = True,
        lifecycle: _Lifecycle | None = None,
        platform: str = "signal",
    ) -> Any:
        with tenant_scope(_TENANT):
            return await begin_link(
                platform,
                body if body is not None else LinkStart(),
                {"signal": links},
                lifecycle or _Lifecycle(),  # type: ignore[arg-type]
                _user("admin"),
                is_admin,
            )

    async def test_an_admin_gets_a_code_to_scan(self) -> None:
        links = _Links()
        started = await self._start(links)
        assert (started.id, started.status, started.qr_svg) == (
            "f1",
            "waiting_for_scan",
            "<svg/>",
        )
        assert links.started == [(_TENANT, "u-admin", None)]

    async def test_a_member_may_not_link(self) -> None:
        with pytest.raises(HTTPException) as refused:
            await self._start(_Links(), is_admin=False)
        assert refused.value.status_code == 403

    async def test_an_own_daemon_is_passed_on_with_a_blank_secret_as_none(
        self,
    ) -> None:
        links = _Links()
        await self._start(
            links,
            body=LinkStart(
                own_daemon=OwnDaemonBody(
                    daemon_url="https://signal.example.test", daemon_secret="  "
                )
            ),
        )
        assert links.started[0][2] == OwnDaemon(
            daemon_url="https://signal.example.test", daemon_secret=None
        )

    async def test_an_own_connection_is_named_by_its_id_alone(self) -> None:
        links = _Links()
        await self._start(links, body=LinkStart(own_bridge_id="b-own"))
        assert links.started[0][2] == OwnConnection(bridge_id="b-own")

    async def test_a_daemon_and_a_connection_together_are_refused(self) -> None:
        links = _Links()
        with pytest.raises(HTTPException) as refused:
            await self._start(
                links,
                body=LinkStart(
                    own_daemon=OwnDaemonBody(
                        daemon_url="https://signal.example.test", daemon_secret=None
                    ),
                    own_bridge_id="b-own",
                ),
            )
        assert refused.value.status_code == 422
        assert links.started == []

    async def test_a_connection_not_in_the_workspace_is_not_found(self) -> None:
        with pytest.raises(HTTPException) as refused:
            await self._start(
                _Links(refusal=LinkNotFound("No messaging app b-x in this workspace.")),
                body=LinkStart(own_bridge_id="b-x"),
            )
        assert refused.value.status_code == 404
        assert refused.value.detail == "No messaging app b-x in this workspace."

    async def test_a_platform_not_installed_by_linking_is_not_found(self) -> None:
        with pytest.raises(HTTPException) as refused:
            await self._start(_Links(), platform="slack")
        assert refused.value.status_code == 404

    async def test_a_platform_whose_flag_is_off_is_not_found(self) -> None:
        with pytest.raises(HTTPException) as refused:
            await self._start(_Links(), lifecycle=_Lifecycle(offered={"slack"}))
        assert refused.value.status_code == 404

    @pytest.mark.parametrize(
        ("refusal", "status"),
        [
            (LinkRefused("the daemon said no"), 422),
            (LinkUnreachable("the daemon did not answer"), 502),
        ],
    )
    async def test_the_daemons_refusal_is_said_in_its_words(
        self, refusal: Exception, status: int
    ) -> None:
        with pytest.raises(HTTPException) as refused:
            await self._start(_Links(refusal=refusal))
        assert refused.value.status_code == status
        assert refused.value.detail == str(refusal)

    async def test_a_busy_link_says_which_and_when_to_try_again(self) -> None:
        with pytest.raises(HTTPException) as refused:
            await self._start(
                _Links(
                    refusal=LinkBusy(
                        "Another link is waiting.",
                        reason="workspace",
                        retry_after_seconds=42,
                    )
                )
            )
        assert refused.value.status_code == 409
        assert refused.value.detail == {
            "message": "Another link is waiting.",
            "reason": "workspace",
            "retry_after_seconds": 42,
        }
        assert refused.value.headers == {"Retry-After": "42"}

    async def test_over_the_hourly_cap_is_429(self) -> None:
        with pytest.raises(HTTPException) as refused:
            await self._start(
                _Links(refusal=LinkRateLimited("Too many.", retry_after_seconds=600))
            )
        assert refused.value.status_code == 429
        assert refused.value.detail["retry_after_seconds"] == 600

    async def test_where_a_link_has_got_to_is_never_cached(self) -> None:
        response = Response()
        with tenant_scope(_TENANT):
            view = await read_link(
                "signal",
                "f1",
                response,
                {"signal": _Links()},
                _Lifecycle(),  # type: ignore[arg-type]
                True,
            )
        assert response.headers["Cache-Control"] == "no-store"
        assert view.bridge_id == "b1"
        assert view.account is not None and view.account.aci == "aci-1"
        assert view.confirmation is not None and view.confirmation.code == "123456"

    async def test_an_unknown_link_is_not_found(self) -> None:
        with tenant_scope(_TENANT), pytest.raises(HTTPException) as refused:
            await read_link(
                "signal",
                "nope",
                Response(),
                {"signal": _Links()},
                _Lifecycle(),  # type: ignore[arg-type]
                True,
            )
        assert refused.value.status_code == 404

    async def test_an_admin_cancels(self) -> None:
        links = _Links()
        with tenant_scope(_TENANT):
            answered = await cancel_link(
                "signal",
                "f1",
                {"signal": links},
                _Lifecycle(),  # type: ignore[arg-type]
                True,
            )
        assert answered.status_code == 204
        assert links.cancelled == ["f1"]

    async def test_a_member_may_not_read_or_cancel(self) -> None:
        with pytest.raises(HTTPException) as reading:
            await read_link(
                "signal",
                "f1",
                Response(),
                {"signal": _Links()},
                _Lifecycle(),  # type: ignore[arg-type]
                False,
            )
        with pytest.raises(HTTPException) as cancelling:
            await cancel_link(
                "signal",
                "f1",
                {"signal": _Links()},
                _Lifecycle(),  # type: ignore[arg-type]
                False,
            )
        assert reading.value.status_code == cancelling.value.status_code == 403
