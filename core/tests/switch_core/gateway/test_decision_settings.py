"""A workspace's decision service, through its routes on real Postgres.

Signed in with real session cookies bound to a workspace: only that
workspace's admins get in, each sees and changes only its own row, the key
never comes back, a model can't be picked, the workspace's own endpoint is
offered only on a self-hosted server, and the Test button asks a stub
decision service.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.db.models import (
    TENANT_ZERO_ID,
    DecisionSettings,
    Tenant,
    TenantMember,
    User,
)
from switch_core.db.stores.decision_settings_store import DecisionSettingsStore
from switch_core.db.stores.user_store import UserStore
from switch_core.decision.client import DynamicDecisionClient
from switch_core.decision.routing import RoutingMode
from switch_core.decision.settings import DecisionAvailability, ServerDefault
from switch_core.gateway import dependencies as gw_deps
from switch_core.gateway.auth import create_jwt
from switch_core.gateway.decision_settings import get_decision_client
from switch_core.gateway.decision_settings import router as decision_router
from switch_core.keys import Keyring
from switch_core.outbound import OutboundPolicy

KEYRING = Keyring.parse("test:" + "d" * 40, legacy_secret=None)
TENANT_B = "decision-settings-tenant-b"
SERVER_URL = "http://decision.test/decide"
ENDPOINT_A = "http://10.9.0.5/decide"
ENDPOINT_B = "http://10.9.0.6/decide"

# The decision service's /health: the server default on a hosted open model,
# with Haiku as its fallback, and the backends an operator may name.
HEALTH: dict[str, Any] = {
    "ok": True,
    "backend": "bedrock_openai",
    "model": "open-model-235b",
    "backends": {
        "default": {
            "backend": "bedrock_openai",
            "model": "open-model-235b",
            "label": "Open Model 235B (Bedrock)",
            "threshold": 0.89,
            "fallback": {"backend": "bedrock", "model": "haiku-model", "after_s": 2.0},
            "is_default": True,
        },
        "bedrock": {
            "backend": "bedrock",
            "model": "haiku-model",
            "label": "Claude Haiku (Bedrock)",
            "threshold": 0.65,
            "fallback": None,
        },
    },
}
SERVER_DEFAULT = {"label": "Open Model 235B (Bedrock)", "model": "open-model-235b"}


class _Service:
    """The decision service behind every URL, recording what it is sent:
    decisions in `calls`, reads of its `/health` (answered with `health` and
    `health_status`) in `health_calls`."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        self.status = 200
        self.health: dict[str, Any] = HEALTH
        self.health_status = 200
        self.health_calls: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/health"):
            self.health_calls.append(str(request.url))
            return httpx.Response(self.health_status, json=self.health)
        self.calls.append(
            (str(request.url), dict(request.headers), json.loads(request.content))
        )
        return httpx.Response(
            self.status,
            json={
                "agent": "deploy-bot",
                "model_choice": "deploy-bot",
                "confidence": 0.88,
                "threshold": 0.6,
                "model": "stub",
                "latency_ms": 4,
            },
        )


def _app(
    session_factory: async_sessionmaker[AsyncSession],
    service: _Service,
    *,
    server_url: str | None = SERVER_URL,
    cloud: bool = False,
    allowed: str = "10.9.0.0/16",
) -> FastAPI:
    async def _session() -> AsyncIterator[AsyncSession]:
        async with session_factory() as session:
            yield session

    client = DynamicDecisionClient(
        session_factory=session_factory,
        availability=DecisionAvailability(
            enabled=True,
            server=ServerDefault(
                endpoint_url=server_url,
                api_key="server-key" if server_url else None,
                endpoint_allowed=not cloud,
            ),
            store=DecisionSettingsStore(),
            default_routing=RoutingMode.FOLLOW_UPS,
        ),
        keyring=KEYRING,
        client=httpx.AsyncClient(transport=httpx.MockTransport(service.handle)),
        # The workspace's endpoints are checked against the policy before the
        # request; the request itself is the stub's.
        guarded_client=httpx.AsyncClient(transport=httpx.MockTransport(service.handle)),
        outbound_policy=OutboundPolicy.parse(allowed),
        timeout_seconds=1.0,
        telemetry=None,
        cache_seconds=60,
    )
    app = FastAPI()
    app.include_router(decision_router)
    app.dependency_overrides[gw_deps.get_session] = _session
    app.dependency_overrides[gw_deps.get_session_factory] = lambda: session_factory
    app.dependency_overrides[gw_deps.get_user_store] = lambda: UserStore()
    app.dependency_overrides[gw_deps.get_config] = lambda: SimpleNamespace(
        keyring=KEYRING, gateway_tenant_choice_enabled=False
    )
    app.dependency_overrides[get_decision_client] = lambda: client
    app.state.client = client
    return app


async def _person(
    session_factory: async_sessionmaker[AsyncSession],
    name: str,
    *,
    tenant_id: str = TENANT_ZERO_ID,
    role: str,
) -> User:
    async with session_factory() as session:
        if tenant_id != TENANT_ZERO_ID and await session.get(Tenant, tenant_id) is None:
            session.add(Tenant(id=tenant_id, slug=tenant_id, name=tenant_id))
            await session.flush()
        user = User(name=name, email=f"{name}@example.invalid", role="user")
        session.add(user)
        await session.flush()
        session.add(TenantMember(tenant_id=tenant_id, user_id=user.id, role=role))
        await session.commit()
        return user


def _as(app: FastAPI, user: User, tenant_id: str = TENANT_ZERO_ID) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        cookies={
            "switch_auth": create_jwt(
                user.id,
                user.email,
                user.role,
                KEYRING,
                tenant_id,
                session_version=0,
                auth_time=datetime.now(UTC),
                session_id=secrets.token_urlsafe(16),
                identity_session=None,
            )
        },
    )


async def _row(
    session_factory: async_sessionmaker[AsyncSession], tenant_id: str
) -> DecisionSettings | None:
    async with session_factory() as session:
        return await session.scalar(
            select(DecisionSettings).where(DecisionSettings.tenant_id == tenant_id)
        )


@pytest.fixture
def service() -> _Service:
    return _Service()


async def test_a_member_who_is_not_an_admin_is_refused_every_route(
    session_factory: async_sessionmaker[AsyncSession], service: _Service
) -> None:
    member = await _person(session_factory, "mallory", role="member")
    async with _as(_app(session_factory, service), member) as client:
        responses = [
            await client.get("/decision-settings"),
            await client.put("/decision-settings", json={"backend": "server_default"}),
            await client.delete("/decision-settings"),
            await client.post("/decision-settings/test", json={"backend": "default"}),
        ]

    assert [r.status_code for r in responses] == [403, 403, 403, 403]
    assert await _row(session_factory, TENANT_ZERO_ID) is None
    assert service.calls == []


async def test_with_no_row_the_server_default_applies_and_is_named(
    session_factory: async_sessionmaker[AsyncSession], service: _Service
) -> None:
    admin = await _person(session_factory, "ada", role="admin")
    async with _as(_app(session_factory, service), admin) as client:
        body = (await client.get("/decision-settings")).json()

    assert body == {
        "backend": "server_default",
        "endpoint": None,
        "has_key": False,
        "threshold": None,
        "endpoint_allowed": True,
        "server_default": SERVER_DEFAULT,
        "available": True,
        "reason": None,
    }


async def test_no_server_default_is_unavailable_and_says_why(
    session_factory: async_sessionmaker[AsyncSession], service: _Service
) -> None:
    admin = await _person(session_factory, "ada", role="admin")
    async with _as(_app(session_factory, service, server_url=None), admin) as client:
        body = (await client.get("/decision-settings")).json()

    assert body["backend"] == "server_default"
    assert body["server_default"] == {"label": None, "model": None}
    assert body["available"] is False
    assert "Message routing" in body["reason"]
    assert service.health_calls == []


async def test_a_threshold_is_saved_with_the_server_default(
    session_factory: async_sessionmaker[AsyncSession], service: _Service
) -> None:
    admin = await _person(session_factory, "ada", role="admin")
    async with _as(_app(session_factory, service), admin) as client:
        saved = await client.put(
            "/decision-settings", json={"backend": "server_default", "threshold": 0.8}
        )

    assert saved.status_code == 200, saved.text
    assert saved.json()["backend"] == "server_default"
    assert saved.json()["threshold"] == 0.8
    row = await _row(session_factory, TENANT_ZERO_ID)
    assert row is not None and (row.backend, row.threshold) == (None, 0.8)


@pytest.mark.parametrize(
    "backend",
    ["haiku_anthropic", "haiku_bedrock", "self_hosted", "gemini", "none", "default"],
)
async def test_a_model_choice_is_refused_as_the_servers(
    session_factory: async_sessionmaker[AsyncSession],
    service: _Service,
    backend: str,
) -> None:
    admin = await _person(session_factory, "ada", role="admin")
    async with _as(_app(session_factory, service), admin) as client:
        await client.put("/decision-settings", json={"backend": "server_default"})
        refused = await client.put(
            "/decision-settings", json={"backend": backend, "api_key": "fake-key"}
        )
        tested = await client.post(
            "/decision-settings/test", json={"backend": backend, "api_key": "k"}
        )

    assert refused.status_code == 422
    assert refused.json()["detail"]["code"] == "backend_not_offered"
    assert "chosen by whoever runs Switch" in refused.json()["detail"]["message"]
    if backend != "default":
        assert tested.status_code == 422
        assert tested.json()["detail"]["code"] == "backend_not_offered"
    row = await _row(session_factory, TENANT_ZERO_ID)
    assert row is not None and row.backend is None
    assert service.calls == [] or backend == "default"


async def test_an_endpoint_is_saved_on_a_self_hosted_server(
    session_factory: async_sessionmaker[AsyncSession], service: _Service
) -> None:
    admin = await _person(session_factory, "ada", role="admin")
    app = _app(session_factory, service)
    async with _as(app, admin) as client:
        saved = await client.put(
            "/decision-settings",
            json={
                "backend": "endpoint",
                "endpoint": ENDPOINT_A,
                "api_key": "fake-key-EndA",
                "threshold": 0.7,
            },
        )
        loaded = await client.get("/decision-settings")

    assert saved.status_code == 200, saved.text
    assert loaded.json() == {
        "backend": "endpoint",
        "endpoint": ENDPOINT_A,
        "has_key": True,
        "threshold": 0.7,
        "endpoint_allowed": True,
        "server_default": SERVER_DEFAULT,
        "available": True,
        "reason": None,
    }
    assert "EndA" not in loaded.text
    row = await _row(session_factory, TENANT_ZERO_ID)
    assert row is not None
    assert KEYRING.decrypt(row.api_key_encrypted or "") == "fake-key-EndA"


async def test_switch_cloud_neither_offers_nor_accepts_an_endpoint(
    session_factory: async_sessionmaker[AsyncSession], service: _Service
) -> None:
    admin = await _person(session_factory, "ada", role="admin")
    async with _as(_app(session_factory, service, cloud=True), admin) as client:
        loaded = await client.get("/decision-settings")
        refused = await client.put(
            "/decision-settings", json={"backend": "endpoint", "endpoint": ENDPOINT_A}
        )
        tested = await client.post(
            "/decision-settings/test",
            json={"backend": "endpoint", "endpoint": ENDPOINT_A},
        )
        threshold = await client.put(
            "/decision-settings", json={"backend": "server_default", "threshold": 0.9}
        )
        default = await client.post(
            "/decision-settings/test", json={"backend": "default"}
        )

    assert loaded.json()["endpoint_allowed"] is False
    assert loaded.json()["backend"] == "server_default"
    for response in (refused, tested):
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "endpoint_not_allowed"
    assert threshold.status_code == 200
    assert default.json()["ok"] is True
    [(url, _, _)] = service.calls
    assert url == SERVER_URL


async def test_an_endpoint_saved_before_switch_cloud_reads_as_the_server_default(
    session_factory: async_sessionmaker[AsyncSession], service: _Service
) -> None:
    admin = await _person(session_factory, "ada", role="admin")
    async with session_factory() as session:
        await DecisionSettingsStore().save(
            session,
            TENANT_ZERO_ID,
            backend="endpoint",
            endpoint=ENDPOINT_A,
            api_key_encrypted=KEYRING.encrypt("fake-key-EndA"),
            threshold=0.6,
        )
        await session.commit()

    async with _as(_app(session_factory, service, cloud=True), admin) as client:
        body = (await client.get("/decision-settings")).json()

    assert body["backend"] == "server_default"
    assert body["endpoint"] is None and body["has_key"] is False
    assert body["threshold"] == 0.6
    assert body["available"] is True


@pytest.mark.parametrize(
    "backend", ["haiku_anthropic", "haiku_bedrock", "self_hosted", "gemini"]
)
async def test_a_saved_model_choice_loads_as_the_server_default(
    session_factory: async_sessionmaker[AsyncSession],
    service: _Service,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    # Saved by an older release, before the migration rewrote it. The CHECK
    # keeps such a value out of this schema, so the store hands it over as
    # the older schema would.
    admin = await _person(session_factory, "ada", role="admin")

    async def older_row(
        store: DecisionSettingsStore, session: AsyncSession, tenant_id: str
    ) -> DecisionSettings:
        return DecisionSettings(
            tenant_id=tenant_id,
            backend=backend,
            endpoint=None,
            api_key_encrypted=None,
            threshold=0.65,
            updated_at=datetime.now(UTC),
        )

    monkeypatch.setattr(DecisionSettingsStore, "get", older_row)
    async with _as(_app(session_factory, service), admin) as client:
        loaded = await client.get("/decision-settings")

    assert loaded.status_code == 200, loaded.text
    assert loaded.json()["backend"] == "server_default"
    assert loaded.json()["threshold"] == 0.65
    assert loaded.json()["available"] is True


async def test_an_endpoint_key_is_kept_only_for_the_same_url(
    session_factory: async_sessionmaker[AsyncSession], service: _Service
) -> None:
    admin = await _person(session_factory, "ada", role="admin")
    async with _as(_app(session_factory, service), admin) as client:
        await client.put(
            "/decision-settings",
            json={
                "backend": "endpoint",
                "endpoint": ENDPOINT_A,
                "api_key": "fake-key-EndA",
            },
        )
        same_url = await client.put(
            "/decision-settings",
            json={"backend": "endpoint", "endpoint": ENDPOINT_A, "threshold": 0.5},
        )
        moved = await client.put(
            "/decision-settings", json={"backend": "endpoint", "endpoint": ENDPOINT_B}
        )
        after_moved = await _row(session_factory, TENANT_ZERO_ID)
        moved_keyless = await client.put(
            "/decision-settings",
            json={"backend": "endpoint", "endpoint": ENDPOINT_B, "clear_api_key": True},
        )
        moved_with_key = await client.put(
            "/decision-settings",
            json={
                "backend": "endpoint",
                "endpoint": ENDPOINT_A,
                "api_key": "fake-key-NewA",
            },
        )
        to_default = await client.put(
            "/decision-settings", json={"backend": "server_default"}
        )

    assert same_url.status_code == 200
    assert same_url.json()["has_key"] is True
    assert moved.status_code == 422
    assert "endpoint changed" in moved.json()["detail"]
    assert after_moved is not None
    assert after_moved.endpoint == ENDPOINT_A
    assert KEYRING.decrypt(after_moved.api_key_encrypted or "") == "fake-key-EndA"
    assert moved_keyless.status_code == 200
    assert moved_keyless.json()["endpoint"] == ENDPOINT_B
    assert moved_keyless.json()["has_key"] is False
    assert moved_with_key.status_code == 200
    assert moved_with_key.json()["has_key"] is True
    assert to_default.json()["has_key"] is False
    row = await _row(session_factory, TENANT_ZERO_ID)
    assert row is not None
    assert (row.backend, row.endpoint, row.api_key_encrypted) == (
        None,
        None,
        None,
    )
    assert service.calls == []


@pytest.mark.parametrize(
    "body",
    [
        {"backend": "server_default", "threshold": 1.5},
        {"backend": "server_default", "threshold": -0.1},
        {"backend": "endpoint", "endpoint": "ftp://10.9.0.5/decide"},
        {"backend": "endpoint"},
        {"backend": "endpoint", "endpoint": "http://10.9.0.5", "api_key": " "},
        {"backend": "somewhere"},
    ],
)
async def test_bad_values_are_refused_and_the_setting_stays(
    session_factory: async_sessionmaker[AsyncSession],
    service: _Service,
    body: dict[str, Any],
) -> None:
    admin = await _person(session_factory, "ada", role="admin")
    async with _as(_app(session_factory, service), admin) as client:
        await client.put("/decision-settings", json={"backend": "server_default"})
        refused = await client.put("/decision-settings", json=body)

    assert refused.status_code == 422
    row = await _row(session_factory, TENANT_ZERO_ID)
    assert row is not None and row.backend is None
    assert row.threshold is None


async def test_a_key_the_server_cannot_decrypt_still_loads(
    session_factory: async_sessionmaker[AsyncSession], service: _Service
) -> None:
    admin = await _person(session_factory, "ada", role="admin")
    lost = Keyring.parse("gone:" + "g" * 40, legacy_secret=None)
    async with session_factory() as session:
        await DecisionSettingsStore().save(
            session,
            TENANT_ZERO_ID,
            backend="endpoint",
            endpoint="http://10.9.0.5/decide",
            api_key_encrypted=lost.encrypt("lost-token"),
            threshold=None,
        )
        await session.commit()

    async with _as(_app(session_factory, service), admin) as client:
        loaded = await client.get("/decision-settings")
        replaced = await client.put(
            "/decision-settings",
            json={
                "backend": "endpoint",
                "endpoint": "http://10.9.0.5/decide",
                "api_key": "new-token",
            },
        )

    assert loaded.status_code == 200
    assert loaded.json()["has_key"] is True
    assert replaced.status_code == 200
    row = await _row(session_factory, TENANT_ZERO_ID)
    assert (
        row is not None and KEYRING.decrypt(row.api_key_encrypted or "") == "new-token"
    )


async def test_delete_returns_the_workspace_to_the_server_default(
    session_factory: async_sessionmaker[AsyncSession], service: _Service
) -> None:
    admin = await _person(session_factory, "ada", role="admin")
    app = _app(session_factory, service)
    async with _as(app, admin) as client:
        await client.put(
            "/decision-settings",
            json={
                "backend": "endpoint",
                "endpoint": ENDPOINT_A,
                "api_key": "fake-key-EndA",
                "threshold": 0.4,
            },
        )
        deleted = await client.delete("/decision-settings")
        body = (await client.get("/decision-settings")).json()

    assert deleted.status_code == 204
    assert body["backend"] == "server_default"
    assert body["threshold"] is None and body["has_key"] is False
    row = await _row(session_factory, TENANT_ZERO_ID)
    assert row is not None and row.backend is None
    # The save dropped the process's cached setting, so it applies at once.
    async with session_factory() as session:
        settings = await app.state.client.settings(session, TENANT_ZERO_ID)
    assert settings.source == "server_default"


async def test_another_workspaces_admin_neither_reads_nor_changes_it(
    session_factory: async_sessionmaker[AsyncSession], service: _Service
) -> None:
    admin_a = await _person(session_factory, "ada", role="admin")
    admin_b = await _person(session_factory, "bea", tenant_id=TENANT_B, role="admin")
    app = _app(session_factory, service)
    async with _as(app, admin_a) as client:
        await client.put(
            "/decision-settings",
            json={
                "backend": "endpoint",
                "endpoint": ENDPOINT_A,
                "api_key": "fake-key-AAAA",
            },
        )

    async with _as(app, admin_b, TENANT_B) as client:
        own = (await client.get("/decision-settings")).json()
        await client.put("/decision-settings", json={"backend": "server_default"})
        await client.delete("/decision-settings")
    async with _as(app, admin_b, TENANT_ZERO_ID) as client:
        forged = [
            await client.get("/decision-settings"),
            await client.put("/decision-settings", json={"backend": "server_default"}),
            await client.delete("/decision-settings"),
        ]

    assert own["backend"] == "server_default" and own["endpoint"] is None
    assert "AAAA" not in json.dumps(own)
    assert [r.status_code for r in forged] == [403, 403, 403]
    assert all("AAAA" not in r.text for r in forged)
    row = await _row(session_factory, TENANT_ZERO_ID)
    assert row is not None and row.backend == "endpoint"


class TestTheTestButton:
    async def test_unsaved_values_are_tried_and_nothing_is_saved(
        self, session_factory: async_sessionmaker[AsyncSession], service: _Service
    ) -> None:
        admin = await _person(session_factory, "ada", role="admin")
        async with _as(_app(session_factory, service), admin) as client:
            tried = await client.post(
                "/decision-settings/test",
                json={
                    "backend": "endpoint",
                    "endpoint": "http://10.9.0.5/decide",
                    "api_key": "own-token",
                },
            )

        assert tried.status_code == 200
        body = tried.json()
        assert body["ok"] is True
        assert body["agent"] == "deploy-bot"
        assert body["confidence"] == 0.88
        assert isinstance(body["latency_ms"], int)
        assert body["error"] is None
        [(url, headers, _)] = service.calls
        assert url == "http://10.9.0.5/decide"
        assert headers["authorization"] == "Bearer own-token"
        assert await _row(session_factory, TENANT_ZERO_ID) is None

    async def test_the_stored_endpoint_key_is_used_for_its_own_url(
        self, session_factory: async_sessionmaker[AsyncSession], service: _Service
    ) -> None:
        admin = await _person(session_factory, "ada", role="admin")
        async with _as(_app(session_factory, service), admin) as client:
            await client.put(
                "/decision-settings",
                json={
                    "backend": "endpoint",
                    "endpoint": ENDPOINT_A,
                    "api_key": "fake-key-EndA",
                },
            )
            tried = await client.post(
                "/decision-settings/test",
                json={"backend": "endpoint", "endpoint": ENDPOINT_A},
            )

        assert tried.json()["ok"] is True
        [(url, headers, _)] = service.calls
        assert url == ENDPOINT_A
        assert headers["authorization"] == "Bearer fake-key-EndA"

    async def test_another_url_asks_for_a_key_and_sends_nothing(
        self, session_factory: async_sessionmaker[AsyncSession], service: _Service
    ) -> None:
        admin = await _person(session_factory, "ada", role="admin")
        async with _as(_app(session_factory, service), admin) as client:
            await client.put(
                "/decision-settings",
                json={
                    "backend": "endpoint",
                    "endpoint": ENDPOINT_A,
                    "api_key": "fake-key-EndA",
                },
            )
            moved = await client.post(
                "/decision-settings/test",
                json={"backend": "endpoint", "endpoint": ENDPOINT_B},
            )
            keyless = await client.post(
                "/decision-settings/test",
                json={
                    "backend": "endpoint",
                    "endpoint": ENDPOINT_B,
                    "clear_api_key": True,
                },
            )

        assert moved.status_code == 200
        assert moved.json()["ok"] is False
        assert moved.json()["error"]["code"] == "not_configured"
        assert "Enter the new endpoint's key" in moved.json()["error"]["message"]
        # Only the keyless try reached the new URL, and it carried no key.
        [(url, headers, _)] = service.calls
        assert keyless.json()["ok"] is True
        assert url == ENDPOINT_B
        assert "authorization" not in headers
        assert "fake-key-EndA" not in json.dumps(headers)

    @pytest.mark.parametrize("backend", ["default", "server_default"])
    async def test_default_uses_the_servers_key_never_the_workspaces(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        service: _Service,
        backend: str,
    ) -> None:
        admin = await _person(session_factory, "ada", role="admin")
        async with _as(_app(session_factory, service), admin) as client:
            await client.put(
                "/decision-settings",
                json={
                    "backend": "endpoint",
                    "endpoint": "http://10.9.0.5/decide",
                    "api_key": "workspace-token",
                },
            )
            tried = await client.post(
                "/decision-settings/test",
                json={"backend": backend, "api_key": "workspace-token"},
            )

        assert tried.json()["ok"] is True
        [(url, headers, _)] = service.calls
        assert url == SERVER_URL
        assert headers["authorization"] == "Bearer server-key"
        assert "x-decision-backend" not in headers
        assert "workspace-token" not in json.dumps(headers)

    async def test_a_refused_key_is_classified(
        self, session_factory: async_sessionmaker[AsyncSession], service: _Service
    ) -> None:
        admin = await _person(session_factory, "ada", role="admin")
        service.status = 401
        async with _as(_app(session_factory, service), admin) as client:
            tried = await client.post(
                "/decision-settings/test",
                json={"backend": "endpoint", "endpoint": "http://10.9.0.5/decide"},
            )

        body = tried.json()
        assert body["ok"] is False
        assert body["error"]["code"] == "unauthorized"
        assert body["error"]["message"]

    async def test_nothing_to_test_is_not_configured(
        self, session_factory: async_sessionmaker[AsyncSession], service: _Service
    ) -> None:
        admin = await _person(session_factory, "ada", role="admin")
        async with _as(
            _app(session_factory, service, server_url=None), admin
        ) as client:
            default = await client.post(
                "/decision-settings/test", json={"backend": "default"}
            )

        assert default.json()["error"]["code"] == "not_configured"
        assert service.calls == []


class TestTheOutboundPolicy:
    @pytest.mark.parametrize("allowed", ["", "169.254.0.0/16"])
    async def test_a_metadata_address_is_always_refused(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        service: _Service,
        allowed: str,
    ) -> None:
        admin = await _person(session_factory, "ada", role="admin")
        async with _as(
            _app(session_factory, service, allowed=allowed), admin
        ) as client:
            refused = await client.put(
                "/decision-settings",
                json={"backend": "endpoint", "endpoint": "http://169.254.169.254/"},
            )
            tested = await client.post(
                "/decision-settings/test",
                json={"backend": "endpoint", "endpoint": "http://169.254.169.254/"},
            )

        assert refused.status_code == 422
        assert "OUTBOUND_ALLOWED_PRIVATE_HOSTS" in refused.json()["detail"]
        assert tested.status_code == 422
        assert "OUTBOUND_ALLOWED_PRIVATE_HOSTS" in tested.json()["detail"]
        assert await _row(session_factory, TENANT_ZERO_ID) is None

    async def test_a_private_address_needs_the_operators_listing(
        self, session_factory: async_sessionmaker[AsyncSession], service: _Service
    ) -> None:
        admin = await _person(session_factory, "ada", role="admin")
        body = {"backend": "endpoint", "endpoint": "http://10.0.0.5:8230"}
        async with _as(_app(session_factory, service, allowed=""), admin) as client:
            refused = await client.put("/decision-settings", json=body)
        async with _as(
            _app(session_factory, service, allowed="10.0.0.5"), admin
        ) as client:
            allowed = await client.put("/decision-settings", json=body)

        assert refused.status_code == 422
        assert "OUTBOUND_ALLOWED_PRIVATE_HOSTS" in refused.json()["detail"]
        assert allowed.status_code == 200
        assert allowed.json()["endpoint"] == "http://10.0.0.5:8230"

    async def test_testing_a_refused_address_is_refused_and_not_sent(
        self, session_factory: async_sessionmaker[AsyncSession], service: _Service
    ) -> None:
        admin = await _person(session_factory, "ada", role="admin")
        async with _as(_app(session_factory, service, allowed=""), admin) as client:
            tried = await client.post(
                "/decision-settings/test",
                json={"backend": "endpoint", "endpoint": "http://10.0.0.5:8230"},
            )

        assert tried.status_code == 422
        assert "OUTBOUND_ALLOWED_PRIVATE_HOSTS" in tried.json()["detail"]
        assert service.calls == []

    async def test_the_server_default_at_a_private_address_is_not_checked(
        self, session_factory: async_sessionmaker[AsyncSession], service: _Service
    ) -> None:
        admin = await _person(session_factory, "ada", role="admin")
        app = _app(
            session_factory,
            service,
            server_url="http://10.1.2.3:8230",
            allowed="",
        )
        async with _as(app, admin) as client:
            tried = await client.post(
                "/decision-settings/test", json={"backend": "default"}
            )

        assert tried.json()["ok"] is True
        [(url, _, _)] = service.calls
        assert url == "http://10.1.2.3:8230/decide"


class TestTheServerDefaultsName:
    async def test_an_older_service_names_its_model_only(
        self, session_factory: async_sessionmaker[AsyncSession], service: _Service
    ) -> None:
        admin = await _person(session_factory, "ada", role="admin")
        service.health = {"ok": True, "backend": "llamacpp", "model": "m"}
        async with _as(_app(session_factory, service), admin) as client:
            body = (await client.get("/decision-settings")).json()

        assert body["server_default"] == {"label": None, "model": "m"}

    @pytest.mark.parametrize("status", [503, 200])
    async def test_an_unreadable_service_names_nothing_and_still_loads(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        service: _Service,
        status: int,
    ) -> None:
        admin = await _person(session_factory, "ada", role="admin")
        service.health_status = status
        if status == 200:
            service.health = ["not", "health"]  # type: ignore[assignment]
        async with _as(_app(session_factory, service), admin) as client:
            loaded = await client.get("/decision-settings")
            saved = await client.put(
                "/decision-settings", json={"backend": "server_default"}
            )

        assert loaded.status_code == 200
        assert loaded.json()["server_default"] == {"label": None, "model": None}
        assert saved.status_code == 200

    async def test_the_reading_is_cached_briefly(
        self, session_factory: async_sessionmaker[AsyncSession], service: _Service
    ) -> None:
        admin = await _person(session_factory, "ada", role="admin")
        async with _as(_app(session_factory, service), admin) as client:
            await client.get("/decision-settings")
            await client.get("/decision-settings")
            await client.put("/decision-settings", json={"backend": "server_default"})

        assert len(service.health_calls) == 1


async def test_a_saved_choice_this_release_does_not_know_loads_as_off(
    session_factory: async_sessionmaker[AsyncSession],
    service: _Service,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A newer release wrote it during a rolling deploy, or before a rollback.
    # The CHECK keeps such a value out of this schema, so the store hands it
    # over as the newer schema would.
    admin = await _person(session_factory, "ada", role="admin")

    async def newer_row(
        store: DecisionSettingsStore, session: AsyncSession, tenant_id: str
    ) -> DecisionSettings:
        return DecisionSettings(
            tenant_id=tenant_id,
            backend="from_the_future",
            endpoint=None,
            api_key_encrypted=None,
            threshold=None,
            updated_at=datetime.now(UTC),
        )

    monkeypatch.setattr(DecisionSettingsStore, "get", newer_row)
    async with _as(_app(session_factory, service), admin) as client:
        loaded = await client.get("/decision-settings")

    assert loaded.status_code == 200, loaded.text
    body = loaded.json()
    assert body["backend"] == "server_default"
    assert body["available"] is False
    assert "doesn't know" in body["reason"]
