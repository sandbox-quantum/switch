"""Where an event came from, and whose it is: the `source` every event carries
and the person a signed-in request reports as."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import FastAPI

from switch_core.telemetry.attribution import (
    SYSTEM,
    Attribution,
    TelemetryAttributionMiddleware,
    attributed,
    attributed_to_person,
    bind_person,
    current_attribution,
    source_of_request,
)


def _headers(**values: str) -> dict[bytes, bytes]:
    return {
        name.replace("_", "-").lower().encode(): value.encode()
        for name, value in values.items()
    }


class TestSourceOfRequest:
    @pytest.mark.parametrize(
        ("headers", "source"),
        [
            # Named by the apps themselves, in any case.
            (_headers(X_Switch_Client="console"), "console"),
            (_headers(X_Switch_Client="Web"), "web"),
            # A name it does not know is read by shape like no name at all.
            (_headers(X_Switch_Client="cli", User_Agent="curl/8.4.0"), "api"),
            # Console releases from before the header: its id to a managed
            # server, its Electron sign-in window, its calls from Node.
            (
                _headers(X_Switch_Console_Id="3f2a9c41-8d7e-4b16-9a55-c0e1d2f47b83"),
                "console",
            ),
            (
                _headers(
                    User_Agent="Mozilla/5.0 (Macintosh) AppleWebKit/537.36 "
                    "switch-console/0.41.0 Chrome/138.0 Electron/37.2.0 Safari/537.36",
                    Sec_Fetch_Mode="navigate",
                ),
                "console",
            ),
            (_headers(User_Agent="node"), "console"),
            (_headers(User_Agent="undici"), "console"),
            # A browser, which is the dashboard.
            (
                _headers(
                    User_Agent="Mozilla/5.0 (X11; Linux x86_64) Firefox/140.0",
                    Sec_Fetch_Mode="cors",
                ),
                "web",
            ),
            (_headers(Sec_Fetch_Mode="cors"), "web"),
            # Everything else.
            (_headers(User_Agent="python-httpx/0.28.1"), "api"),
            ({}, "api"),
        ],
    )
    def test_each_kind_of_caller_is_told_apart(
        self, headers: dict[bytes, bytes], source: str
    ) -> None:
        assert source_of_request(headers) == source


class TestBinding:
    def test_nothing_bound_is_system(self) -> None:
        assert current_attribution() == SYSTEM

    async def test_a_binding_holds_inside_its_block_only(self) -> None:
        with attributed("web", person="user-1"):
            assert current_attribution() == Attribution("web", "user-1")
            with attributed("agent", person=None):
                assert current_attribution() == Attribution("agent", None)
            assert current_attribution() == Attribution("web", "user-1")
        assert current_attribution() == SYSTEM

    async def test_naming_the_person_keeps_the_source(self) -> None:
        with attributed("console", person=None):
            with attributed_to_person("user-1"):
                assert current_attribution() == Attribution("console", "user-1")
            bind_person("user-2")
            assert current_attribution() == Attribution("console", "user-2")

    async def test_a_task_started_inside_a_binding_does_not_inherit_it(self) -> None:
        """A bridge or a queue's worker started from a request outlives it, and
        what it reports is not that request's doing."""
        with attributed("web", person="user-1"):
            seen = await asyncio.create_task(_attribution_now())
        assert seen == SYSTEM

    async def test_a_task_binds_its_own(self) -> None:
        async def bound() -> Attribution:
            with attributed("messaging_app", person=None):
                return current_attribution()

        with attributed("web", person="user-1"):
            assert await asyncio.create_task(bound()) == Attribution(
                "messaging_app", None
            )


async def _attribution_now() -> Attribution:
    return current_attribution()


class TestMiddleware:
    async def test_a_route_runs_attributed_to_its_caller(self) -> None:
        app = FastAPI()

        @app.get("/where")
        async def where() -> dict[str, str | None]:
            seen = current_attribution()
            return {"source": seen.source, "person": seen.person}

        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=TelemetryAttributionMiddleware(app)),
            base_url="http://test",
        )
        async with client:
            console = await client.get("/where", headers={"X-Switch-Client": "console"})
            script = await client.get("/where", headers={"User-Agent": "curl/8"})

        assert console.json() == {"source": "console", "person": None}
        assert script.json() == {"source": "api", "person": None}
