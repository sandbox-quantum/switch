"""Who may do what with an installed messaging app.

An OAuth install creates a connection, which is the deployment operator's, and
every route keeps exactly the operator check it had. A claim-based platform
(Telegram) is different in one respect: one chat is a room, not a connection.
So an admin connects the first chat — which turns the platform on for the
organisation — and after that members connect and disconnect chats, while
removing all of them is an admin's again.

The routes are called directly with a fake service: the rules here are about
the caller, and the service's own behaviour is tested against Postgres
elsewhere.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy.orm import Session
from starlette.requests import Request

from switch_core.bridges.collaboration.install import MessagingInstallError
from switch_core.bridges.collaboration.install_service import ClaimLink
from switch_core.db.models import User
from switch_core.gateway.messaging_installs import (
    InstallRequest,
    begin_claim,
    begin_install,
    disconnect_install,
    installable_platforms,
    list_installs,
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
    returns_to: list[str | None] = field(default_factory=list)
    # The chat's room is the member's own, who may change it.
    rooms: dict[str, SimpleNamespace] = field(
        default_factory=lambda: {"t1": _room(owner_id="u-user")}
    )

    def platforms(self) -> list[str]:
        return ["slack", "telegram"]

    def installer(self, platform: str) -> Any:
        if platform not in self.platforms():
            raise MessagingInstallError(f"no {platform} app")
        return SimpleNamespace(installs_by_claim=platform == "telegram")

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

    async def begin(
        self, session: Any, *, platform: str, user_id: str, return_to: str | None
    ) -> str:
        self.returns_to.append(return_to)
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


_DASHBOARD = "https://switch.example"


def _config(*origins: str) -> Any:
    """The settings `allowed_origins` reads, naming `origins` as the server's."""
    public, *extra = origins or (None,)
    return SimpleNamespace(
        gateway_public_url=public,
        frontend_base_url=None,
        gateway_sso_enabled=False,
        gateway_oidc_redirect_url=None,
        gateway_extra_origins=list(extra),
    )


def _request(**headers: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/messaging-apps/slack/install",
            "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        }
    )


async def _begin(
    service: _Service,
    *,
    is_admin: bool = True,
    body: InstallRequest | None = None,
    request: Request | None = None,
    config: Any = None,
) -> Any:
    with tenant_scope(_TENANT):
        return await begin_install(
            "slack",
            request or _request(origin=_DASHBOARD, host="switch.example"),
            _Session(),  # type: ignore[arg-type]
            service,  # type: ignore[arg-type]
            config or _config(_DASHBOARD),
            _user(),
            is_admin,
            body,
        )


class TestWhatIsOffered:
    async def test_a_tenant_admin_sees_oauth_platforms_and_claimable_ones(self) -> None:
        offered = await installable_platforms(
            _Session(),
            _Service(connected=False),
            True,  # type: ignore[arg-type]
        )
        assert offered.platforms == ["slack"]
        (telegram,) = offered.claimable
        assert telegram.can_add_chat

    async def test_a_member_is_offered_no_oauth_install(self) -> None:
        offered = await installable_platforms(
            _Session(),
            _Service(connected=True),
            False,  # type: ignore[arg-type]
        )
        assert offered.platforms == []

    async def test_a_member_may_add_a_chat_once_it_is_connected(self) -> None:
        offered = await installable_platforms(
            _Session(),
            _Service(connected=True),
            False,  # type: ignore[arg-type]
        )
        (telegram,) = offered.claimable
        assert telegram.can_add_chat

    async def test_a_member_may_not_turn_it_on(self) -> None:
        offered = await installable_platforms(
            _Session(),
            _Service(connected=False),
            False,  # type: ignore[arg-type]
        )
        (telegram,) = offered.claimable
        assert not telegram.can_add_chat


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
    async def test_a_member_cannot_start_an_oauth_install(self) -> None:
        with pytest.raises(HTTPException) as refused:
            await _begin(_Service(), is_admin=False)
        assert refused.value.status_code == 403

    async def test_a_tenant_admin_can(self) -> None:
        started = await _begin(_Service())
        assert started.authorize_url == "https://slack.example/authorize"

    async def test_a_member_cannot_disconnect_an_oauth_install(self) -> None:
        service = _Service()
        with tenant_scope(_TENANT), pytest.raises(HTTPException) as refused:
            await disconnect_install("s1", _Session(), service, _user(), False)  # type: ignore[arg-type]
        assert refused.value.status_code == 403
        assert service.disconnected == []


class TestChats:
    async def test_a_member_sees_only_the_chats(self) -> None:
        listed = await list_installs(_Session(), _Service(), _user(), False)  # type: ignore[arg-type]
        assert [i.platform for i in listed.installs] == ["telegram"]

    async def test_a_tenant_admin_sees_everything(self) -> None:
        listed = await list_installs(_Session(), _Service(), _user(), True)  # type: ignore[arg-type]
        assert [i.platform for i in listed.installs] == ["slack", "telegram"]

    async def test_each_is_listed_by_the_name_it_still_has(self) -> None:
        listed = await list_installs(_Session(), _Service(), _user(), True)  # type: ignore[arg-type]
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
        listed = await list_installs(_Session(), service, _user(), False)  # type: ignore[arg-type]
        assert listed.installs == []

    async def test_its_owner_does(self) -> None:
        service = _Service(
            rooms={"t1": _room(owner_id="u-user", read="private", write="private")}
        )
        listed = await list_installs(_Session(), service, _user(), False)  # type: ignore[arg-type]
        assert [i.id for i in listed.installs] == ["t1"]

    async def test_an_admin_does(self) -> None:
        service = _Service(rooms={"t1": _room(read="private", write="private")})
        listed = await list_installs(_Session(), service, _user(), True)  # type: ignore[arg-type]
        assert "t1" in [i.id for i in listed.installs]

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
            await disconnect_install("t1", _Session(), service, _user(), True)  # type: ignore[arg-type]
        assert service.disconnected == ["t1"]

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


class TestWhereTheInstallReturns:
    """A dashboard page names a path to come back to; the origin is the
    request's own, and only one of the server's."""

    async def test_with_no_body_there_is_nowhere_to_return(self) -> None:
        """Switch Console sends none, and no Origin either."""
        service = _Service()
        await _begin(service, request=_request(host="switch.example"))
        assert service.returns_to == [None]

    async def test_a_path_is_put_on_the_requests_own_origin(self) -> None:
        service = _Service()
        await _begin(
            service, body=InstallRequest(return_to="/settings/messaging?tab=apps")
        )
        assert service.returns_to == [f"{_DASHBOARD}/settings/messaging?tab=apps"]

    async def test_with_no_origins_configured_the_requests_own_host_is_one(
        self,
    ) -> None:
        service = _Service()
        await _begin(
            service,
            body=InstallRequest(return_to="/settings"),
            request=_request(origin="http://localhost:3000", host="localhost:3000"),
            config=_config(),
        )
        assert service.returns_to == ["http://localhost:3000/settings"]

    @pytest.mark.parametrize(
        "return_to",
        [
            "//evil.com",
            "https://evil.com/x",
            "\\evil",
            "/\\evil.com",
            "relative",
            "",
            "/settings\nLocation: https://evil.com",
            "/" + "a" * 2048,
        ],
    )
    async def test_anything_but_a_dashboard_path_is_refused(
        self, return_to: str
    ) -> None:
        service = _Service()
        with pytest.raises(HTTPException) as refused:
            await _begin(service, body=InstallRequest(return_to=return_to))
        assert refused.value.status_code == 400
        assert "return_to" in refused.value.detail
        assert service.returns_to == []

    @pytest.mark.parametrize(
        "headers",
        [
            {"origin": "https://evil.com", "host": "switch.example"},
            {"origin": "null", "host": "switch.example"},
            {"host": "switch.example"},
        ],
    )
    async def test_a_foreign_or_missing_origin_is_refused(
        self, headers: dict[str, str]
    ) -> None:
        service = _Service()
        with pytest.raises(HTTPException) as refused:
            await _begin(
                service,
                body=InstallRequest(return_to="/settings"),
                request=_request(**headers),
            )
        assert refused.value.status_code == 400
        assert "Origin" in refused.value.detail
        assert service.returns_to == []

    async def test_with_no_origins_configured_another_host_is_refused(
        self,
    ) -> None:
        with pytest.raises(HTTPException) as refused:
            await _begin(
                _Service(),
                body=InstallRequest(return_to="/settings"),
                request=_request(origin="https://evil.com", host="switch.example"),
                config=_config(),
            )
        assert refused.value.status_code == 400
