"""The install callback, through the public routes.

The service tests cover what connecting does; these cover what the browser
sees: a valid callback connects at once, and the outcome goes back to the
dashboard page the install was started from when there is one, and is shown
on a plain page here when there is not.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from switch_core.bridges.collaboration.install_routes import (
    create_messaging_install_router,
)
from switch_core.db.models import MessagingInstallState
from switch_core.db.session_scope import tenant_session
from tests.conftest import RLSHarness

from .test_install_service import _ORIGIN, _begin, _fixture

pytestmark = pytest.mark.no_ambient_tenant

_DASHBOARD = "https://dash.example/settings/messaging"


def _client(service: object) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(create_messaging_install_router(service))  # type: ignore[arg-type]
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=_ORIGIN)


async def _callback(service: object, **params: str) -> httpx.Response:
    async with _client(service) as client:
        return await client.get("/messaging/slack/oauth/callback", params=params)


def _returned_to(response: httpx.Response) -> tuple[str, dict[str, list[str]]]:
    """Where a redirect goes, without its query, and the query it carries."""
    assert response.status_code == 303, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    parts = urlsplit(response.headers["location"])
    return (
        f"{parts.scheme}://{parts.netloc}{parts.path}",
        parse_qs(parts.query, keep_blank_values=True),
    )


class TestWithNowhereToReturnTo:
    """Started from Switch Console, which opens the system browser."""

    async def test_the_callback_connects_and_says_so_on_a_page(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _fixture(rls_harness)
        state = await _begin(rls_harness.restricted, fixture, fixture.tenant_a)

        response = await _callback(fixture.service, code="the-code", state=state)

        assert response.status_code == 200
        assert "Slack is connected" in response.text
        assert "Switch Console" in response.text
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
        """An unsigned state names nowhere trusted to send the browser."""
        fixture = await _fixture(rls_harness)

        response = await _callback(fixture.service, code="the-code", state="v1.aaa.bbb")

        assert response.status_code == 400
        assert "not one Switch recognises" in response.text
        assert fixture.lifecycle.registered == []


class TestBackToTheDashboard:
    """Started from a dashboard page, which every outcome returns to."""

    async def test_a_connected_install_returns_with_its_bridge(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _fixture(rls_harness)
        state = await _begin(
            rls_harness.restricted,
            fixture,
            fixture.tenant_a,
            f"{_DASHBOARD}?tab=apps&messaging_install=failed&messaging_error=old",
        )

        response = await _callback(fixture.service, code="the-code", state=state)

        where, query = _returned_to(response)
        assert where == _DASHBOARD
        async with tenant_session(rls_harness.restricted, fixture.tenant_a) as session:
            (install,) = await fixture.service.list_installs(session)
        assert install.bridge_id is not None
        assert query == {
            "tab": ["apps"],
            "messaging_install": ["connected"],
            "messaging_platform": ["slack"],
            "messaging_bridge_id": [install.bridge_id],
        }

    async def test_a_refusal_on_the_platform_returns_cancelled_and_spends_nothing(
        self, rls_harness: RLSHarness
    ) -> None:
        """The person pressed Cancel on the consent screen. The state is read
        for where to return, not burnt."""
        fixture = await _fixture(rls_harness)
        state = await _begin(
            rls_harness.restricted, fixture, fixture.tenant_a, _DASHBOARD
        )

        response = await _callback(
            fixture.service,
            error="access_denied",
            error_description="The user denied the request",
            state=state,
        )

        where, query = _returned_to(response)
        assert where == _DASHBOARD
        assert query == {
            "messaging_install": ["cancelled"],
            "messaging_platform": ["slack"],
        }
        assert fixture.installer.redeem_calls == []
        async with rls_harness.owner() as session:
            consumed = (
                await session.scalars(
                    select(MessagingInstallState.consumed_at).where(
                        MessagingInstallState.tenant_id == fixture.tenant_a
                    )
                )
            ).one()
        assert consumed is None

    async def test_a_failure_returns_with_what_the_page_would_have_said(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _fixture(rls_harness)
        state = await _begin(
            rls_harness.restricted, fixture, fixture.tenant_a, _DASHBOARD
        )
        fixture.lifecycle.claim_conflict = (
            f"Slack workspace {fixture.workspace} is already claimed"
        )

        response = await _callback(fixture.service, code="the-code", state=state)

        where, query = _returned_to(response)
        assert where == _DASHBOARD
        assert query == {
            "messaging_install": ["failed"],
            "messaging_platform": ["slack"],
            "messaging_error": [
                f"Slack workspace {fixture.workspace} is already claimed"
            ],
        }
        assert fixture.lifecycle.registered == []

    async def test_a_replayed_callback_returns_failed(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _fixture(rls_harness)
        state = await _begin(
            rls_harness.restricted, fixture, fixture.tenant_a, _DASHBOARD
        )
        await _callback(fixture.service, code="the-code", state=state)

        response = await _callback(fixture.service, code="the-code", state=state)

        _, query = _returned_to(response)
        assert query["messaging_install"] == ["failed"]
        assert "already been used" in query["messaging_error"][0]
        assert len(fixture.lifecycle.registered) == 1

    async def test_a_callback_missing_its_code_returns_failed(
        self, rls_harness: RLSHarness
    ) -> None:
        fixture = await _fixture(rls_harness)
        state = await _begin(
            rls_harness.restricted, fixture, fixture.tenant_a, _DASHBOARD
        )

        response = await _callback(fixture.service, state=state)

        _, query = _returned_to(response)
        assert query["messaging_install"] == ["failed"]
        assert query["messaging_error"] == [
            "Slack did not send back everything this needs. Start the install "
            "again from Switch."
        ]
        assert fixture.installer.redeem_calls == []
