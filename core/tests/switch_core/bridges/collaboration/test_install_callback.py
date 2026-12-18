"""The install callback, through the public routes.

The service tests cover what connecting does; these cover what the browser
sees: a valid callback connects at once and says so on a plain page, which
closes itself where the browser lets it.
"""

from __future__ import annotations

import base64
import hashlib
import re

import httpx
import pytest
from fastapi import FastAPI

from switch_core.bridges.collaboration.install_routes import (
    create_messaging_install_router,
)
from tests.conftest import RLSHarness

from .test_install_service import _ORIGIN, _begin, _fixture

pytestmark = pytest.mark.no_ambient_tenant


def _client(service: object) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(create_messaging_install_router(service))  # type: ignore[arg-type]
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=_ORIGIN)


async def _callback(service: object, **params: str) -> httpx.Response:
    async with _client(service) as client:
        return await client.get("/messaging/slack/oauth/callback", params=params)


class TestTheCallback:
    """In the tab the install began in, wherever that was opened."""

    async def test_the_callback_connects_and_says_so_on_a_page(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _fixture(rls_harness)
        state = await _begin(rls_harness.restricted, fixture, fixture.tenant_a)

        response = await _callback(fixture.service, code="the-code", state=state)

        assert response.status_code == 200
        assert "Slack is connected" in response.text
        assert "close this tab" in response.text
        assert "<form" not in response.text
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert len(fixture.lifecycle.registered) == 1

    async def test_a_workspace_another_holds_is_explained_on_a_page(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _fixture(rls_harness)
        state = await _begin(rls_harness.restricted, fixture, fixture.tenant_a)
        fixture.lifecycle.claim_conflict = (
            f"Slack workspace {fixture.workspace} is already claimed"
        )

        response = await _callback(fixture.service, code="the-code", state=state)

        assert response.status_code == 409
        assert "Workspace already connected" in response.text
        assert "already claimed" in response.text
        assert fixture.lifecycle.registered == []

    async def test_a_refusal_on_the_platform_is_shown_on_a_page(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _fixture(rls_harness)
        state = await _begin(rls_harness.restricted, fixture, fixture.tenant_a)

        response = await _callback(fixture.service, error="access_denied", state=state)

        assert response.status_code == 200
        assert "Install cancelled" in response.text
        assert fixture.lifecycle.registered == []

    async def test_a_forged_state_is_refused_on_a_page(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _fixture(rls_harness)

        response = await _callback(fixture.service, code="the-code", state="v1.aaa.bbb")

        assert response.status_code == 400
        assert "not one Switch recognises" in response.text
        assert fixture.lifecycle.registered == []

    async def test_only_a_connected_page_closes_itself_and_its_script_is_allowed(
        self, rls_harness: RLSHarness
    ) -> None:
        """The one script, allowed by its hash: a hash out of step with the
        script would leave the tab open with a CSP error instead."""
        fixture = await _fixture(rls_harness)
        state = await _begin(rls_harness.restricted, fixture, fixture.tenant_a)

        connected = await _callback(fixture.service, code="the-code", state=state)
        cancelled = await _callback(fixture.service, error="access_denied", state=state)

        scripts = re.findall(r"<script>(.*?)</script>", connected.text)
        assert scripts == ["window.close();"]
        digest = base64.b64encode(hashlib.sha256(scripts[0].encode()).digest()).decode()
        assert f"'sha256-{digest}'" in connected.headers["content-security-policy"]
        assert "<script>" not in cancelled.text
