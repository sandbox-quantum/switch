"""The assembled gateway app, for tests that call the skills routes as a
browser would: through the real router, its body limit and its origin check,
over an in-process client.

Who is signed in, and which workspace they act in, are the first items of two
lists the caller keeps, so a test changes either between requests.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import MagicMock

import httpx
from fastapi import FastAPI, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.body_limit import BodyLimit
from switch_core.db.models import User
from switch_core.db.stores.agent_store import AgentStore
from switch_core.db.stores.organization_store import OrganizationStore
from switch_core.db.stores.user_store import UserStore
from switch_core.gateway.app import create_gateway_app
from switch_core.gateway.auth import get_current_user, require_admin
from switch_core.gateway.dependencies import (
    get_session,
    get_session_factory,
    get_system_session,
)
from switch_core.organization_directory import LocalDirectory
from switch_core.tenant_context import tenant_scope
from tests.route_cache import cached_routes
from tests.switch_core.test_config_teams_app import _config


def gateway_client(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user_ref: list[User],
    tenant_id_ref: list[str] | None = None,
    feature_flags_enabled: str = "skills",
    room_store: Any = None,
    client_lifecycle: Any = None,
) -> httpx.AsyncClient:
    config = _config(
        gateway_public_url="http://test",
        feature_flags_enabled=feature_flags_enabled,
    )
    # Inside the route cache, FastAPI analyses the gateway's routes once per
    # process rather than once per app.
    with cached_routes():
        gw: Any = create_gateway_app(
            agent_store=AgentStore(),
            room_store=room_store if room_store is not None else MagicMock(),
            room_group_store=MagicMock(),
            room_service=MagicMock(),
            chat_service=MagicMock(),
            bridge_store=MagicMock(),
            client_lifecycle=(
                client_lifecycle if client_lifecycle is not None else MagicMock()
            ),
            collab_lifecycle=MagicMock(),
            event_buffer=MagicMock(),
            session_factory=session_factory,
            user_store=UserStore(),
            user_changes=MagicMock(),
            external_user_store=MagicMock(),
            api_key_store=MagicMock(),
            invitation_store=MagicMock(),
            join_domain_store=MagicMock(),
            organization_store=OrganizationStore(),
            organization_directory=LocalDirectory(),
            template_store=MagicMock(),
            usage_store=MagicMock(),
            budget_store=MagicMock(),
            resource_service=MagicMock(),
            protocol=MagicMock(),
            install_service=None,
            invite_mailer=None,
            connector_apps=MagicMock(**{"github_app.return_value": None}),
            config=config,
            trust_connection_check=MagicMock(),
        )

    async def _db_session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as s:
            if tenant_id_ref is not None:
                with tenant_scope(tenant_id_ref[0]):
                    yield s
            else:
                yield s

    def _current_user() -> User:
        return user_ref[0]

    def _admin_user() -> User:
        u = user_ref[0]
        if u.role != "admin":
            raise HTTPException(status_code=403, detail="Admin access required")
        return u

    gw.dependency_overrides[get_session] = _db_session
    gw.dependency_overrides[get_system_session] = _db_session
    gw.dependency_overrides[get_session_factory] = lambda: session_factory
    gw.dependency_overrides[get_current_user] = _current_user
    gw.dependency_overrides[require_admin] = _admin_user

    root = FastAPI()
    root.mount("/gateway", gw)
    guarded = BodyLimit(
        root,
        request_max_bytes=4 * 1024 * 1024,
        upload_max_bytes=26 * 1024 * 1024,
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=guarded),
        base_url="http://test",
        headers={"origin": "http://test"},
    )
